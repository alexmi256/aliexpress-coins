"""The browse-and-wait executor: one page, one timer chip, one verification (#24).

Most paying tasks in the roster share a shape: open a page, wait out a dwell
requirement, collect if the page offers a control, come back, and verify that the
badge moved. The sponsored-items, check-in-to-win and learn-to-save families are
all that shape, so they share this executor and only the catalogue's
``wait_seconds`` differs.

The measured contract is the timer chip, not a fixed sleep
(docs/05-app-knowledge.md §5):

* a floating chip at the **right edge** of the page shows a red ``Ns`` pill while
  the dwell requirement runs, then a green pill with a check mark;
* OCR reads ``12s``, ``1s`` and then no digits, so the wait is a **poll**: look
  for ``\\b\\d+s\\b`` in the right-hand band, and proceed when it disappears;
* the timer starts during page load, so the first reading can be well below the
  catalogue's bound. ``wait_seconds`` therefore bounds the poll; it is never the
  sleep. A chip that never appears is a finding carried in the report, not a
  reason to wait longer.

Three rules keep the executor safe while it is on an ordinary shopping page:

* **the deny list never leaves the dispatch point** — this module only ever taps
  the row's own action (re-resolved from the current frame), a popup control, or
  a control whose label is an explicit ``Collect``/``Claim`` variant. It never
  scans for ``Buy``, ``Add to cart`` or a product tile;
* **no remembered point** — the action is found with
  :func:`~aliexpress_coins.perception.layout.find_action_in_row` after the row is
  located by its title in the frame that is about to be tapped;
* **the screen is the authority** — a tap is not a completion. The badge must
  advance, the row must disappear from a *trusted* task surface, or the row must
  read as completed. A tap that changed nothing is ``failed``.

The run always leaves the app on the coins page. The destination page's back
stack is not trustworthy (two BACK presses leave the app), so the return is the
measured shortcut route (docs/07-navigation-map.md §1), followed by a poll for
the coin-page markers. The same route is fired again after the verification
surface has been read.
"""

from __future__ import annotations

import json
import logging
import re
import time
import unicodedata
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from enum import StrEnum

from aliexpress_coins.control.controller import LOGGER_NAME, Controller, TapRecord
from aliexpress_coins.control.errors import InputError, PopupUnclosable
from aliexpress_coins.control.popups import DismissReport, PopupCorpus, dismiss_after
from aliexpress_coins.perception.errors import StateTimeout
from aliexpress_coins.perception.layout import (
    DEFAULT_ACTION_LABELS,
    ProgressBadge,
    Row,
    find_action_in_row,
    find_progress_badge,
    group_rows,
    row_of,
    row_tolerance,
)
from aliexpress_coins.perception.matching import (
    DEFAULT_MIN_OCR_SCORE,
    DEFAULT_MIN_SCORE,
    find_all,
    find_text,
    normalize,
    similarity,
)
from aliexpress_coins.perception.scroll import (
    SCROLL_START_FRACTION,
    SCROLL_VIEWPORT_FRACTION,
    STABLE_FRAME_MAX_DIFFERENCE,
    scroll_until_found,
)
from aliexpress_coins.perception.snapshot import Snapshot, TextBox
from aliexpress_coins.perception.state import CaptureSource, ScreenState, classify
from aliexpress_coins.perception.templates import TemplateStore
from aliexpress_coins.perception.waits import (
    CountdownEnding,
    CountdownReading,
    CountdownStatus,
    wait_for_countdown,
    wait_for_text_gone,
    wait_until_stable,
)
from aliexpress_coins.runner.errors import RunInterrupted
from aliexpress_coins.runner.safety import RunAborted
from aliexpress_coins.runner.state import DailyStateStore
from aliexpress_coins.tasks.catalogue import AllowedTaskSpec, TaskCategory
from aliexpress_coins.tasks.discovery import (
    BoostList,
    RosterEntry,
    merge_orphan_known_titles,
    open_boost_list,
    row_has_claimed_marker,
)
from aliexpress_coins.tasks.dispatch import authorization_of
from aliexpress_coins.tasks.errors import TaskError
from aliexpress_coins.tasks.surface import (
    REDEEM_MARKER,
    RouteFirer,
    Surface,
    SurfaceRoute,
    classify_surface,
    contains_text,
    has_task_rows,
    is_boost_page,
    is_coin_page,
    is_coin_store,
    is_empty_boost,
    is_event_page,
    is_home_feed,
    is_non_app_surface,
    is_recently_viewed_list,
    is_search_landing,
    is_search_results,
    is_surprise_grid,
    is_task_surface,
)

__all__ = [
    'COLLECT_LABELS',
    'DONE_LABELS',
    'MAX_PRESSES',
    'PAGE_DID_NOT_LOAD',
    'REDEEM_INTERSTITIAL',
    'SURFACE_LOST_FRAMES',
    'TIMER_CHIP_BOTTOM_FRACTION',
    'TIMER_CHIP_RIGHT_FRACTION',
    'TIMER_CHIP_TOP_FRACTION',
    'Arrival',
    'BrowseOutcome',
    'BrowseResult',
    'ChipObservation',
    'ChipReading',
    'ChipStatus',
    'ChipWait',
    'FrameEvidence',
    'ReturnResult',
    'find_collect_control',
    'find_task_row',
    'find_timer_chip',
    'progress_unchanged_detail',
    'return_to_coins_page',
    'row_not_found_detail',
    'run_browse_task',
    'wait_for_timer_chip',
]

MAX_PRESSES = 3
"""The most times one task page may be entered before the executor gives up.

A task that needs a second tap exists; a task that needs five is a broken page.
The budget counts entry presses only. Popup closes, the optional ``Collect`` tap
and the navigation back are separate and each bounded on its own.
"""

DEFAULT_LOAD_TIMEOUT = 15.0
"""How long the task surface may spend loading before the executor stops waiting."""

DEFAULT_ARRIVAL_TIMEOUT = 10.0
"""How long one press may take to leave the task list for the destination page."""

DEFAULT_LOAD_INTERVAL = 0.5
"""How often capture is polled while a page is loading."""

DEFAULT_CHIP_INTERVAL = 0.5
"""How often the timer chip is polled while its digits are visible."""

DEFAULT_RETURN_TIMEOUT = 20.0
"""How long one shortcut re-entry may take to show the coin-page markers."""

DEFAULT_RETURN_INTERVAL = 0.5
"""How often the return route is polled."""

DEFAULT_RETURN_ATTEMPTS = 2
"""The bounded number of shortcut re-entries spent trying to reach the coin page."""

SURFACE_LOST_FRAMES = 3
"""How many consecutive polls may leave the task surface before the task fails.

One foreign frame can be a popup, a repaint or a transition. Three consecutive
frames without the destination header/chip is a replaced page, so the wait stops
there instead of polling its timer chip to the catalogue bound (#218).
"""

TIMER_CHIP_RIGHT_FRACTION = 0.72
"""The left edge of the right-hand band that may hold the timer chip.

The measured chip sits at ``x ≈ 0.97 · width`` (docs/05 §5). The band is wide
enough for the digits box rather than the pill's artwork, and is a fraction of
the frame so it ports to another geometry.
"""

TIMER_CHIP_TOP_FRACTION = 0.12
TIMER_CHIP_BOTTOM_FRACTION = 0.88
"""The vertical band a timer chip may occupy, excluding the system-UI bars.

The measured chip is mid-height. The system bars carry a clock and a battery
percentage, and neither is a dwell indicator.
"""

COLLECT_LABELS: tuple[str, ...] = (
    'Collect',
    'Collect now',
    'Collect reward',
    'Claim',
    'Claim reward',
)
"""The controls a browse page may offer after the dwell requirement is met.

Only these labels are tapped on the destination page. A generic action word is
deliberately absent: the deny policy guards the task list, but the destination
is an ordinary shopping surface and this module must not learn to press a
purchase control because it happens to sit next to a ``Collect`` button.
"""

DONE_LABELS: tuple[str, ...] = ('Claimed', 'Collected', 'Completed', 'Done', 'Finished')
"""Wording a row uses after the app considers it finished."""

MAX_COLLECT_WIDTH_FRACTION = 0.35
MAX_COLLECT_HEIGHT_FRACTION = 0.12
"""A collect *control* is a button, not a full-width banner.

The coupon page's ``Collect all: C$…`` bar is deliberately excluded: it is not a
browse-task payout and a third of the frame is already wider than any measured
task control.
"""

REDEEM_INTERSTITIAL = 'redeem_interstitial'
"""The corpus family name of the unclosable reward interstitial."""

PAGE_DID_NOT_LOAD = 'page_did_not_load'
"""The destination opened by GO never rendered before the arrival bound (#202).

This is not a task failure: the app never produced a page, so the family's
attempt budget and day blacklist must not be charged for it.
"""

_TIMER_DIGITS = re.compile(r'^\s*(?P<seconds>\d{1,3})\s*s\s*$', re.IGNORECASE)
"""OCR reads the running chip as ``12s``; case and inner spaces are ignored."""

_CHECK_TOKENS = frozenset({'check'})


class BrowseOutcome(StrEnum):
    """What one browse-task attempt actually did."""

    COMPLETED = 'completed'
    FAILED = 'failed'
    SKIPPED = 'skipped'
    SURFACE_INCOMPLETE = 'surface_incomplete'
    """The app opened a page that never rendered; no task attempt is spent (#202)."""


class ChipStatus(StrEnum):
    """How the timer-chip poll ended."""

    CLEARED = 'cleared'
    ALREADY_CLEAR = 'already_clear'
    ABSENT = 'absent'
    TIMED_OUT = 'timed_out'
    NOT_WAITED = 'not_waited'
    NOT_ARRIVED = 'not_arrived'
    SURFACE_LOST = 'surface_lost'
    """The task destination was replaced by a foreign page before the wait ended."""


@dataclass(frozen=True, slots=True)
class ChipReading:
    """One OCR read of the right-edge dwell chip."""

    text: str | None
    countdown: int | None
    checked: bool
    box: TextBox | None = None

    @property
    def running(self) -> bool:
        """Whether the chip is counting down (a ``Ns`` pill)."""
        return self.countdown is not None

    @property
    def clear(self) -> bool:
        """Whether the chip reads as the green check state."""
        return self.countdown is None and self.checked

    def as_dict(self) -> dict[str, object]:
        """Render the reading for the run report."""
        record: dict[str, object] = {
            'text': self.text,
            'countdown': self.countdown,
            'checked': self.checked,
        }
        if self.box is not None:
            record['box'] = list(self.box.bbox)
            record['target'] = list(self.box.center)
        return record


@dataclass(frozen=True, slots=True)
class ChipObservation:
    """One poll of the timer chip."""

    elapsed: float
    reading: ChipReading | None

    def as_dict(self) -> dict[str, object]:
        """Render the observation for the run report."""
        return {
            'elapsed': self.elapsed,
            'reading': None if self.reading is None else self.reading.as_dict(),
        }


@dataclass(frozen=True, slots=True)
class ChipWait:
    """The whole timer-chip poll, including what ended it and when."""

    status: ChipStatus
    observations: tuple[ChipObservation, ...] = ()
    elapsed: float = 0.0
    bound: float = 0.0
    initial: ChipReading | None = None
    final: ChipReading | None = None
    ended_by: CountdownEnding | None = None
    verified: bool = False
    detail: str = ''
    frame: Snapshot | None = field(default=None, compare=False, repr=False)
    missed_surfaces: int = 0
    """The frame that ended a surface-lost poll, kept for the failure report."""

    def __post_init__(self) -> None:
        object.__setattr__(self, 'observations', tuple(self.observations))

    @property
    def seen(self) -> bool:
        """Whether a running countdown was observed at least once."""
        return any(item.reading is not None and item.reading.running for item in self.observations)

    @property
    def ready(self) -> bool:
        """Whether the chip positively reported the dwell requirement met."""
        return self.status in (ChipStatus.CLEARED, ChipStatus.ALREADY_CLEAR)

    def as_dict(self) -> dict[str, object]:
        """Render the poll for ``run.json``."""
        return {
            'status': self.status.value,
            'ended_by': None if self.ended_by is None else self.ended_by.value,
            'verified': self.verified,
            'detail': self.detail,
            'seen': self.seen,
            'ready': self.ready,
            'elapsed': self.elapsed,
            'bound': self.bound,
            'initial': None if self.initial is None else self.initial.as_dict(),
            'final': None if self.final is None else self.final.as_dict(),
            'missed_surfaces': self.missed_surfaces,
            'observations': [item.as_dict() for item in self.observations],
        }


@dataclass(frozen=True, slots=True)
class FrameEvidence:
    """What one frame showed, kept for a failure report.

    The image itself belongs to the artifact store (#31). This is the text a
    human needs to understand why a verdict was reached: the surface variant, the
    row (if any), its badge, its action, and the labels OCR returned.
    """

    surface: str
    row: str | None
    badge: str | None
    action: str | None
    labels: tuple[str, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, 'labels', tuple(self.labels))

    def as_dict(self) -> dict[str, object]:
        """Render the evidence for the run report."""
        return {
            'surface': self.surface,
            'row': self.row,
            'badge': self.badge,
            'action': self.action,
            'labels': list(self.labels),
        }


@dataclass(frozen=True, slots=True)
class Arrival:
    """Whether a tap left the task list and reached the destination page."""

    snapshot: Snapshot
    arrived: bool
    on_task_list: bool
    on_coin_page: bool
    elapsed: float
    history: tuple[str, ...] = ()
    dismiss: DismissReport | None = None
    stop: str | None = None
    left_app: bool = False
    app_foreground: bool | None = None
    evidence: FrameEvidence | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, 'history', tuple(self.history))

    @property
    def never_rendered(self) -> bool:
        """Whether a loading destination was the only page GO opened (#202).

        A loading frame that later becomes the task list is a swallowed or
        bounced tap, not an unrendered destination: the executor may still
        press again. A loading frame followed by a settled page is an arrival.
        Only a wait that saw loading and ended without arriving, while also
        leaving the task list, means the destination itself never painted.
        """
        return (
            not self.arrived
            and not self.left_app
            and not self.on_task_list
            and ScreenState.LOADING.value in self.history
        )

    def as_dict(self) -> dict[str, object]:
        """Render the arrival evidence for the run report."""
        record: dict[str, object] = {
            'arrived': self.arrived,
            'on_task_list': self.on_task_list,
            'on_coin_page': self.on_coin_page,
            'elapsed': self.elapsed,
            'history': list(self.history),
            'stop': self.stop,
            'left_app': self.left_app,
            'app_foreground': self.app_foreground,
            'evidence': None if self.evidence is None else self.evidence.as_dict(),
        }
        if self.dismiss is not None:
            record['dismiss'] = self.dismiss.as_dict()
        return record


@dataclass(frozen=True, slots=True)
class ReturnResult:
    """The outcome of the guaranteed return to the coins page."""

    returned: bool
    reentered: bool
    attempts: int
    route: SurfaceRoute
    elapsed: float
    snapshot: Snapshot | None = None
    navigations: tuple[SurfaceRoute, ...] = ()
    history: tuple[str, ...] = ()
    error: str | None = None
    dismissals: tuple[DismissReport, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, 'navigations', tuple(self.navigations))
        object.__setattr__(self, 'history', tuple(self.history))
        object.__setattr__(self, 'dismissals', tuple(self.dismissals))

    def merged(self, later: ReturnResult) -> ReturnResult:
        """Combine this return sweep with a later verification return."""
        return replace(
            later,
            attempts=self.attempts + later.attempts,
            navigations=self.navigations + later.navigations,
            history=self.history + later.history,
            elapsed=self.elapsed + later.elapsed,
            dismissals=self.dismissals + later.dismissals,
        )

    def as_dict(self) -> dict[str, object]:
        """Render the return evidence for the run report."""
        return {
            'returned': self.returned,
            'reentered': self.reentered,
            'attempts': self.attempts,
            'route': self.route.value,
            'elapsed': self.elapsed,
            'navigations': [item.value for item in self.navigations],
            'history': list(self.history),
            'error': self.error,
            'dismissals': [report.as_dict() for report in self.dismissals],
        }


@dataclass(frozen=True, slots=True)
class BrowseResult:
    """One browse-task attempt, the evidence behind it and whether state changed.

    ``verification`` names the proof: ``progress_advanced``, ``progress_complete``,
    ``row_claimed`` (the same row carries a drawn claim marker or a completed
    badge), ``progress_unchanged`` (the row was read and its badge did not
    advance), ``row_gone``, ``action_completed``, ``action_gone``,
    ``daily_limit``, ``row_complete``, ``row_vanished``, ``no_change`` (present
    but no readable badge establishes a change), ``no_observation`` (the row was
    absent and no positive signal could prove it gone), ``return_failed``,
    ``redeem_interstitial`` or ``not_settled``. ``detail`` is the report-safe
    sentence.
    """

    key: str
    title: str
    outcome: BrowseOutcome
    verification: str
    detail: str
    limit: int
    done_today_before: int
    done_today_after: int
    wait_seconds: float
    progress_before: ProgressBadge | None = None
    progress_after: ProgressBadge | None = None
    before: FrameEvidence | None = None
    after: FrameEvidence | None = None
    presses: int = 0
    taps: tuple[TapRecord, ...] = ()
    collect: TapRecord | None = None
    chip: ChipWait | None = None
    arrival: Arrival | None = None
    return_state: ReturnResult | None = None
    dismissals: tuple[DismissReport, ...] = ()
    stop: str | None = None
    recorded: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, 'taps', tuple(self.taps))
        object.__setattr__(self, 'dismissals', tuple(self.dismissals))

    @property
    def completed(self) -> bool:
        """Whether the task was verified and the completion recorded."""
        return self.outcome is BrowseOutcome.COMPLETED

    @property
    def failed(self) -> bool:
        """Whether the screen did not prove the task."""
        return self.outcome is BrowseOutcome.FAILED

    @property
    def skipped(self) -> bool:
        """Whether the executor did no work because the spec or the app says stop."""
        return self.outcome is BrowseOutcome.SKIPPED

    @property
    def badge_before(self) -> str | None:
        """The progress badge exactly as OCR read it before the task."""
        return self.progress_before.text if self.progress_before is not None else None

    @property
    def badge_after(self) -> str | None:
        """The progress badge exactly as OCR read it after the task."""
        return self.progress_after.text if self.progress_after is not None else None

    @property
    def badge_change(self) -> str | None:
        """The ``before -> after`` badge pair the acceptance report quotes."""
        before = self.badge_before
        after = self.badge_after
        if before is None and after is None:
            return None
        return f'{before if before is not None else "?"} -> {after if after is not None else "?"}'

    @property
    def returned(self) -> bool:
        """Whether the run finished on the coins page."""
        return self.return_state is not None and self.return_state.returned

    def as_dict(self) -> dict[str, object]:
        """Render the result for ``run.json`` without losing the evidence."""
        return {
            'key': self.key,
            'title': self.title,
            'outcome': self.outcome.value,
            'verification': self.verification,
            'detail': self.detail,
            'limit': self.limit,
            'done_today_before': self.done_today_before,
            'done_today_after': self.done_today_after,
            'wait_seconds': self.wait_seconds,
            'badge_before': self.badge_before,
            'badge_after': self.badge_after,
            'badge_change': self.badge_change,
            'before': None if self.before is None else self.before.as_dict(),
            'after': None if self.after is None else self.after.as_dict(),
            'presses': self.presses,
            'taps': [tap.as_dict() for tap in self.taps],
            'collect': None if self.collect is None else self.collect.as_dict(),
            'chip': None if self.chip is None else self.chip.as_dict(),
            'arrival': None if self.arrival is None else self.arrival.as_dict(),
            'return': None if self.return_state is None else self.return_state.as_dict(),
            'dismissals': [report.as_dict() for report in self.dismissals],
            'stop': self.stop,
            'recorded': self.recorded,
        }


@dataclass(frozen=True, slots=True)
class _Verdict:
    """The internal answer from one verification frame."""

    status: str
    decisive: bool
    detail: str
    badge: ProgressBadge | None = None
    evidence: FrameEvidence | None = None


def find_timer_chip(snapshot: Snapshot) -> ChipReading | None:
    """Read the right-edge dwell chip, or return ``None``.

    Only boxes inside the measured right-hand band and the content height are
    considered, so the status-bar clock and a product title that happens to read
    ``12s`` are not mistaken for the timer. A running ``Ns`` label wins over a
    check mark; the check is the *clear* state and has no digits.
    """
    top = snapshot.height * TIMER_CHIP_TOP_FRACTION
    bottom = snapshot.height * TIMER_CHIP_BOTTOM_FRACTION
    left = snapshot.width * TIMER_CHIP_RIGHT_FRACTION

    running: TextBox | None = None
    seconds: int | None = None
    checked: TextBox | None = None

    for box in snapshot.boxes:
        if box.score < DEFAULT_MIN_OCR_SCORE:
            continue
        centre_x, centre_y = box.center
        if centre_x < left or not top <= centre_y <= bottom:
            continue
        text = unicodedata.normalize('NFKC', box.text)
        match = _TIMER_DIGITS.match(text)
        if match is not None:
            candidate = int(match.group('seconds'))
            if running is None or box.bbox[2] > running.bbox[2]:
                running = box
                seconds = candidate
            continue
        if normalize(text) in _CHECK_TOKENS and (checked is None or box.bbox[2] > checked.bbox[2]):
            checked = box

    if running is not None:
        return ChipReading(text=running.text, countdown=seconds, checked=False, box=running)
    if checked is not None:
        return ChipReading(text=checked.text, countdown=None, checked=True, box=checked)
    return None


def wait_for_timer_chip(
    capture: CaptureSource,
    *,
    timeout: float,
    interval: float = DEFAULT_CHIP_INTERVAL,
    initial: Snapshot | None = None,
    is_destination: Callable[[Snapshot], bool] | None = None,
    surface: Callable[[Snapshot], bool] | None = None,
    surface_lost_after: int = SURFACE_LOST_FRAMES,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> ChipWait:
    """Poll the timer chip until its digits vanish, bounded by ``timeout``.

    The poll is the shared :func:`~aliexpress_coins.perception.waits.wait_for_countdown`
    primitive: the chip read is the evidence, and the result is translated back
    into the executor's report shape. The first observation may be supplied as
    ``initial`` so the frame that proved the destination arrived is not captured
    twice. If that frame has no chip the poll returns ``absent`` immediately: a
    chip that never appears is a finding, not a reason to keep sleeping.
    ``is_destination`` lets the caller stop before a chip could exist (the tap
    never left the task list).

    ``surface`` adds the #218 check: every poll proves the task destination is
    still the page on screen. ``surface_lost_after`` consecutive foreign frames
    end the wait as ``surface_lost`` (carrying the frame that proved it), so a
    replaced page is never polled to the chip deadline and a foreign ``Ns``
    product badge cannot be read as the dwell.

    The wait is ended by a *read*, not by a sleep: every iteration captures,
    classifies the chip and only then sleeps at most ``interval``.
    """
    if timeout < 0:
        raise ValueError(f'timeout must not be negative, got {timeout!r}')
    if interval <= 0:
        raise ValueError(f'interval must be positive, got {interval!r}')
    if surface_lost_after < 1:
        raise ValueError(f'surface_lost_after must be positive, got {surface_lost_after!r}')
    if timeout == 0:
        return ChipWait(status=ChipStatus.NOT_WAITED, bound=0.0)
    if surface is not None:
        return _wait_for_chip_on_surface(
            capture,
            timeout=timeout,
            interval=interval,
            frame=initial if initial is not None else _capture(capture),
            surface=surface,
            surface_lost_after=surface_lost_after,
            clock=clock,
            sleep=sleep,
        )

    frame = initial if initial is not None else _capture(capture)
    read_frame: Callable[[Snapshot], CountdownReading | None] = _read_chip
    started: float | None = None
    if is_destination is not None:
        destination = is_destination
        started = clock()

        def _read_destination(snapshot: Snapshot) -> CountdownReading | None:
            if not destination(snapshot):
                raise _NotDestination
            return _read_chip(snapshot)

        read_frame = _read_destination

    try:
        wait = wait_for_countdown(
            capture,
            timeout=timeout,
            interval=interval,
            initial=frame,
            read=read_frame,
            clock=clock,
            sleep=sleep,
        )
    except _NotDestination:
        # The old per-poll contract: a frame that stops being the destination
        # ends the wait at the first poll that sees it, not at the chip deadline.
        return ChipWait(
            status=ChipStatus.NOT_ARRIVED,
            elapsed=max(0.0, clock() - started) if started is not None else 0.0,
            bound=timeout,
        )
    observations = tuple(
        ChipObservation(
            elapsed=item.elapsed,
            reading=None if item.reading is None else _chip_from_countdown(item.reading),
        )
        for item in wait.observations
    )
    if wait.status in (CountdownStatus.CLEARED, CountdownStatus.VERIFIED):
        status = ChipStatus.CLEARED if wait.seen else ChipStatus.ALREADY_CLEAR
    elif wait.status is CountdownStatus.TIMED_OUT:
        status = ChipStatus.TIMED_OUT
    else:
        status = ChipStatus.ABSENT

    return ChipWait(
        status=status,
        observations=observations,
        elapsed=wait.elapsed,
        bound=timeout,
        initial=observations[0].reading if observations else None,
        final=observations[-1].reading if observations else None,
        ended_by=wait.ended_by,
        verified=wait.verified,
        detail=wait.detail,
    )


def _wait_for_chip_on_surface(
    capture: CaptureSource,
    *,
    timeout: float,
    interval: float,
    frame: Snapshot,
    surface: Callable[[Snapshot], bool],
    surface_lost_after: int,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
) -> ChipWait:
    """Wait for the dwell chip only while the task destination is still there.

    A running chip is read only on a frame that still proves the destination.
    When the page is replaced the poll counts consecutive foreign frames and
    stops at the bound with :attr:`ChipStatus.SURFACE_LOST`, keeping the frame so
    the caller can name what was on screen (#218).
    """
    started = clock()
    deadline = started + timeout
    budget = max(1, int(timeout / interval) + 2)
    observations: list[ChipObservation] = []
    misses = 0
    seen_positive = False
    attempts = 0

    while True:
        now = clock()
        attempts += 1
        on_surface = surface(frame)
        misses = 0 if on_surface else misses + 1
        reading = _read_chip(frame) if on_surface else None
        report_reading = None if reading is None else _chip_from_countdown(reading)
        observations.append(ChipObservation(elapsed=max(0.0, now - started), reading=report_reading))

        if on_surface and reading is not None and reading.running:
            seen_positive = True

        if misses >= surface_lost_after:
            return _surface_wait_result(
                ChipStatus.SURFACE_LOST,
                observations,
                timeout=timeout,
                detail=(
                    f'the task destination was replaced by a foreign surface for '
                    f'{misses} consecutive frame(s) before the dwell chip cleared'
                ),
                frame=frame,
                misses=misses,
            )

        if on_surface and reading is not None and reading.clear:
            return _surface_wait_result(
                ChipStatus.CLEARED if seen_positive else ChipStatus.ALREADY_CLEAR,
                observations,
                timeout=timeout,
                detail='the countdown chip already showed its cleared state',
                frame=frame,
            )
        if on_surface and seen_positive and reading is None:
            return _surface_wait_result(
                ChipStatus.CLEARED,
                observations,
                timeout=timeout,
                detail='the countdown chip disappeared from the task surface',
                frame=frame,
            )
        if on_surface and not seen_positive and reading is None:
            return _surface_wait_result(
                ChipStatus.ABSENT,
                observations,
                timeout=timeout,
                detail='no countdown chip was visible on the task surface',
                frame=frame,
            )

        now = clock()
        if attempts >= budget or now >= deadline:
            return _surface_wait_result(
                ChipStatus.TIMED_OUT,
                observations,
                timeout=timeout,
                detail='the deadline was reached before the countdown cleared',
                frame=frame,
            )
        sleep(min(interval, max(0.0, deadline - now)))
        frame = _capture(capture)


def _surface_wait_result(
    status: ChipStatus,
    observations: Sequence[ChipObservation],
    *,
    timeout: float,
    detail: str,
    frame: Snapshot,
    misses: int = 0,
) -> ChipWait:
    """Build the report shape for the surface-aware chip poll."""
    return ChipWait(
        status=status,
        observations=tuple(observations),
        elapsed=max(0.0, observations[-1].elapsed if observations else 0.0),
        bound=timeout,
        initial=observations[0].reading if observations else None,
        final=observations[-1].reading if observations else None,
        detail=detail,
        frame=frame,
        missed_surfaces=misses,
    )


class _NotDestination(Exception):
    """Internal signal: the frame stopped being the expected destination.

    Raised from the countdown reader so the shared wait can stop on the frame
    that bounced, rather than waiting for a chip that will never return. It is
    caught inside :func:`wait_for_timer_chip` and never escapes the module.
    """


def _read_chip(snapshot: Snapshot) -> CountdownReading | None:
    """Adapt the measured chip reader to the generic countdown seam."""
    reading = find_timer_chip(snapshot)
    if reading is None:
        return None
    return CountdownReading(
        text=reading.text,
        seconds=reading.countdown,
        checked=reading.checked,
        box=reading.box,
    )


def _chip_from_countdown(reading: CountdownReading) -> ChipReading:
    """Translate one primitive reading back into the executor's report shape."""
    return ChipReading(
        text=reading.text,
        countdown=reading.seconds,
        checked=reading.checked,
        box=reading.box,
    )


def find_collect_control(snapshot: Snapshot) -> TextBox | None:
    """Return a small ``Collect``/``Claim`` control the page offers, if any.

    A control has to be a button-sized box. The coupon page's full-width
    ``Collect all`` banner is excluded by both dimensions, and a label that only
    appears as ordinary body text is not tapped.
    """
    best: TextBox | None = None
    best_key: tuple[float, float, float] | None = None
    for label in COLLECT_LABELS:
        for match in find_all(snapshot, label, min_score=DEFAULT_MIN_SCORE, min_ocr_score=DEFAULT_MIN_OCR_SCORE):
            box = match.box
            if box.width > snapshot.width * MAX_COLLECT_WIDTH_FRACTION:
                continue
            if box.height > snapshot.height * MAX_COLLECT_HEIGHT_FRACTION:
                continue
            key = (match.score, match.ocr_score, box.bbox[2])
            if best_key is None or key > best_key:
                best_key = key
                best = box
    return best


def find_task_row(
    snapshot: Snapshot,
    title: str,
    *,
    subtitle_patterns: Sequence[str] = (),
) -> tuple[Row | None, TextBox | None, ProgressBadge | None]:
    """Find ``title``'s row and resolve its own action from the current frame.

    The row is located by its label, then the action is read with
    :func:`find_action_in_row`. A remembered button position would point at
    another task as soon as the roster reorders. ``subtitle_patterns`` are the
    title's own catalogue aliases; they prove that a split title and button
    belong to one card before they are rejoined.
    """
    match = find_text(snapshot, title, min_score=DEFAULT_MIN_SCORE, min_ocr_score=DEFAULT_MIN_OCR_SCORE)
    if match is None:
        # A wrapped title (``Check in to win Shopping`` / ``credits``) has no
        # single OCR box carrying the full label. The catalogue subtitle alias
        # is the same family, so it locates the card without a second lookup.
        for pattern in subtitle_patterns:
            if pattern == title:
                continue
            match = find_text(snapshot, pattern, min_score=DEFAULT_MIN_SCORE, min_ocr_score=DEFAULT_MIN_OCR_SCORE)
            if match is not None:
                break
    if match is None:
        return None, None, None
    rows = list(group_rows(snapshot.boxes, snapshot.geometry))
    rows = merge_orphan_known_titles(
        snapshot,
        rows,
        DEFAULT_ACTION_LABELS,
        row_tolerance(snapshot.boxes, snapshot.geometry),
        subtitle_patterns={title: tuple(subtitle_patterns)},
    )
    row = row_of(rows, match)
    if row is None:
        return None, None, None
    return row, find_action_in_row(row), find_progress_badge(row)


def progress_unchanged_detail(
    title: str,
    before: ProgressBadge | None,
    observed: ProgressBadge | None,
    *,
    advanced: int = 1,
) -> str:
    """Name the expected next badge against the one actually read.

    Browse tasks and the surprise-items executor share this wording so a report
    says ``progress_unchanged: expected 3/6, saw 2/6`` rather than the generic
    "still present" sentence (#99, #100). The expected value advances ``before``
    by the units the executor believes it earned; an unreadable observation is
    named as such instead of being invented.
    """
    if before is None:
        expected = 'a changed badge'
    else:
        expected_value = min(before.completed + max(0, advanced), before.total)
        expected = f'{expected_value}/{before.total}'
    seen = 'unreadable' if observed is None else observed.text
    return f'progress_unchanged: expected {expected}, saw {seen} ({title!r})'


def _surface_name(snapshot: Snapshot) -> str:
    """Name the task surface a verification frame showed, for a failure detail."""
    if is_home_feed(snapshot):
        return 'home feed'
    if is_boost_page(snapshot):
        return 'boost list'
    if _is_coin_page(snapshot):
        return 'coin page'
    if is_coin_store(snapshot):
        return 'coin store'
    if is_recently_viewed_list(snapshot):
        return 'Recently viewed list'
    if is_event_page(snapshot):
        return 'event landing'
    return 'current surface'


def _expected_surface_name(spec: AllowedTaskSpec) -> str:
    """Name the destination the task wait is supposed to stay on."""
    if spec.key == 'recently_viewed':
        return "the 'Recently viewed' list ('Recently viewed' + 'Stack Coins, Save More!')"
    if spec.key == 'sponsored_items':
        return "the coin store ('Use coins for discounts')"
    if spec.key == 'shopping_credits_checkin':
        return 'the invite-only event landing'
    return f'the {spec.key!r} destination page'


def _is_foreign_browse_surface(snapshot: Snapshot) -> bool:
    """Whether a frame is a known app page a browse destination can never be.

    The landing check is deliberately positive for the surfaces this project can
    name. An uncatalogued shopping destination stays acceptable; the measured
    home feed, coin page, boost list and other task surfaces do not (#218).
    """
    return (
        is_home_feed(snapshot)
        or is_boost_page(snapshot)
        or is_coin_page(snapshot)
        or is_surprise_grid(snapshot)
        or is_search_landing(snapshot)
        or is_search_results(snapshot)
        or is_non_app_surface(snapshot)
    )


def _destination_surface() -> Callable[[Snapshot], bool]:
    """Build the per-poll predicate that proves the browse destination remains.

    The predicate is deliberately conservative: only a positively named foreign
    app surface (home feed, coin page, boost list, another task page) fails it.
    An uncatalogued shopping destination, or a destination temporarily covered by
    a popup, stays acceptable; the chip read still decides whether the dwell is
    running or finished (#218).
    """

    def on_destination(snapshot: Snapshot) -> bool:
        return not _is_foreign_browse_surface(snapshot)

    return on_destination


def _surface_lost_detail(title: str, expected: str, snapshot: Snapshot, misses: int) -> str:
    """Name the expected destination and the foreign frame that replaced it."""
    labels = tuple(
        box.text.strip() for box in snapshot.boxes if box.score >= DEFAULT_MIN_OCR_SCORE and box.text.strip()
    )
    read = ', '.join(repr(label) for label in labels[:6]) or 'no readable labels'
    return (
        f'surface_lost: expected {expected} for {title!r}; saw the {_surface_name(snapshot)} '
        f'(labels={read}) for {misses} consecutive frame(s); no completion was recorded'
    )


def row_not_found_detail(title: str, snapshot: Snapshot) -> str:
    """Name the row that was searched for and why its absence is not proof.

    ``no_observation`` is reserved for an absent row that no positive signal can
    prove gone. Naming the surface keeps it distinct from ``progress_unchanged``,
    where the row was read and its badge did not move (#99). Browse, quiz and
    notifications share this sentence so their reports cannot drift apart.
    """
    return f'{title!r} was not found on the {_surface_name(snapshot)}; the surface cannot prove it is gone'


def return_to_coins_page(
    controller: Controller,
    capture: CaptureSource,
    corpus: PopupCorpus,
    navigate: RouteFirer,
    *,
    snapshot: Snapshot | None = None,
    templates: TemplateStore | None = None,
    route: SurfaceRoute = SurfaceRoute.SHORTCUT,
    timeout: float = DEFAULT_RETURN_TIMEOUT,
    interval: float = DEFAULT_RETURN_INTERVAL,
    attempts: int = DEFAULT_RETURN_ATTEMPTS,
    settle: float = 0.0,
    force_reentry: bool = False,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    logger: logging.Logger | None = None,
    on_dismiss: Callable[[DismissReport], None] | None = None,
) -> ReturnResult:
    """Re-enter the coins page through the shortcut route and prove it arrived.

    The route is a *navigation* command, not a BACK press: two BACKs leave the
    app (docs/05 §5b). Each attempt fires the route once and polls for the two
    coin-page markers. A popup that appears on arrival is swept through the one
    dismissal loop; the redeem interstitial is accepted as an arrival because the
    coins page is what it covers. ``force_reentry`` ignores a coin-page-shaped
    snapshot after foreground loss and fires the route anyway; the pre-loss
    frame is not evidence that the app is currently foregrounded.
    """
    if timeout <= 0:
        raise ValueError(f'timeout must be positive, got {timeout!r}')
    if interval <= 0:
        raise ValueError(f'interval must be positive, got {interval!r}')
    if attempts < 1:
        raise ValueError(f'attempts must be positive, got {attempts!r}')
    if settle < 0:
        raise ValueError(f'settle must not be negative, got {settle!r}')

    log = logger if logger is not None else logging.getLogger(LOGGER_NAME)
    started = clock()
    navigations: list[SurfaceRoute] = []
    history: list[str] = []
    dismissals: list[DismissReport] = []
    current = snapshot if snapshot is not None else _capture(capture)
    if not force_reentry and _on_coins_page(current):
        return ReturnResult(
            returned=True,
            reentered=False,
            attempts=0,
            route=route,
            elapsed=max(0.0, clock() - started),
            snapshot=current,
            history=(classify(current).state.value,),
            dismissals=tuple(dismissals),
        )

    error: str | None = None
    for attempt in range(1, attempts + 1):
        try:
            navigate(route)
        except RunAborted, RunInterrupted:
            raise
        except Exception as exc:  # the return is a guarantee; record and retry
            error = f'{type(exc).__name__}: {exc}'
            _warn(log, 'return_navigation_failed', attempt=attempt, detail=error)
            continue
        navigations.append(route)
        deadline = clock() + timeout

        while True:
            frame = _capture(capture)
            classification = classify(frame)
            history.append(classification.state.value)
            if _on_coins_page(frame):
                return ReturnResult(
                    returned=True,
                    reentered=True,
                    attempts=attempt,
                    route=route,
                    elapsed=max(0.0, clock() - started),
                    snapshot=frame,
                    navigations=tuple(navigations),
                    history=tuple(history),
                    dismissals=tuple(dismissals),
                )
            if classification.state is ScreenState.POPUP:
                try:
                    report = dismiss_after(
                        controller,
                        capture,
                        corpus,
                        templates=templates,
                        settle=settle,
                        clock=clock,
                        sleep=sleep,
                        logger=log,
                    )
                    dismissals.append(report)
                    if on_dismiss is not None:
                        on_dismiss(report)
                except PopupUnclosable:
                    if contains_text(frame, REDEEM_MARKER):
                        return ReturnResult(
                            returned=True,
                            reentered=True,
                            attempts=attempt,
                            route=route,
                            elapsed=max(0.0, clock() - started),
                            snapshot=frame,
                            navigations=tuple(navigations),
                            history=tuple(history),
                            dismissals=tuple(dismissals),
                        )
                    raise
                if report.frames and _on_coins_page(report.frames[-1].snapshot):
                    return ReturnResult(
                        returned=True,
                        reentered=True,
                        attempts=attempt,
                        route=route,
                        elapsed=max(0.0, clock() - started),
                        snapshot=report.frames[-1].snapshot,
                        navigations=tuple(navigations),
                        history=tuple(history),
                        dismissals=tuple(dismissals),
                    )
            now = clock()
            if now >= deadline:
                break
            sleep(min(interval, max(0.0, deadline - now)))
        if settle:
            # The settle after a failed attempt means "let the page stop
            # rendering before trying the route again". Poll for actual
            # stability instead of spending the whole budget on a blind sleep;
            # an unstable page still ends at the same bound.
            wait_until_stable(
                capture,
                timeout=settle,
                interval=min(interval, settle),
                hold=0.0,
                initial=frame,
                clock=clock,
                sleep=sleep,
            )

    return ReturnResult(
        returned=False,
        reentered=bool(navigations),
        attempts=attempts,
        route=route,
        elapsed=max(0.0, clock() - started),
        navigations=tuple(navigations),
        history=tuple(history),
        error=error,
        dismissals=tuple(dismissals),
    )


def run_browse_task(
    controller: Controller,
    capture: CaptureSource,
    corpus: PopupCorpus,
    state: DailyStateStore,
    entry: RosterEntry,
    *,
    navigate: RouteFirer,
    snapshot: Snapshot | None = None,
    templates: TemplateStore | None = None,
    route: SurfaceRoute = SurfaceRoute.SHORTCUT,
    load_timeout: float = DEFAULT_LOAD_TIMEOUT,
    arrival_timeout: float = DEFAULT_ARRIVAL_TIMEOUT,
    load_interval: float = DEFAULT_LOAD_INTERVAL,
    chip_interval: float = DEFAULT_CHIP_INTERVAL,
    return_timeout: float = DEFAULT_RETURN_TIMEOUT,
    return_interval: float = DEFAULT_RETURN_INTERVAL,
    return_attempts: int = DEFAULT_RETURN_ATTEMPTS,
    settle: float = 0.0,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    logger: logging.Logger | None = None,
    app_foreground: Callable[[], bool | None] | None = None,
    warm_start: Callable[[], None] | None = None,
    record_foreground_loss: Callable[[str, Snapshot], None] | None = None,
) -> BrowseResult:
    """Run one browse-and-wait task from an allowed roster row.

    The executor re-resolves the row's action from the current frame, presses it
    up to :data:`MAX_PRESSES` times with a re-check between presses, sweeps
    popups, polls the timer chip inside the catalogue's ``wait_seconds`` bound,
    taps one small ``Collect``/``Claim`` control if the page offers one, returns
    to the coins page through the shortcut route, and verifies the result on the
    strongest available signal.

    State is checked before the first capture. A task whose daily count has
    reached ``max_per_run`` is ``skipped`` before any tap. Only a verified
    completion is recorded, so an unchanged badge stays a failure the next run
    retries.

    ``app_foreground`` is an optional package-level probe. It is consulted for
    an otherwise unknown destination so a launcher with icons is not mistaken
    for an app page. The measured clock/date frame is recognised from the
    screenshot alone; either signal stops the arrival wait and sends the run
    through the shortcut recovery route before completion is judged.
    ``warm_start`` is called whenever foreground loss is detected, even if the
    package probe could not confirm it, so a cold deep link cannot recreate the
    documented empty-boost failure.
    """
    log = logger if logger is not None else logging.getLogger(LOGGER_NAME)
    spec = _allowed_spec(entry)
    limit = spec.max_per_run
    done_before = state.count(spec.key)
    if done_before >= limit:
        result = _skipped(
            spec,
            entry.title,
            done_before,
            limit,
            verification='daily_limit',
            detail=f'{spec.key!r} already completed {done_before} time(s) today; the limit is {limit}',
        )
        _log_result(log, result)
        return result

    if load_timeout <= 0:
        raise ValueError(f'load_timeout must be positive, got {load_timeout!r}')
    if arrival_timeout <= 0:
        raise ValueError(f'arrival_timeout must be positive, got {arrival_timeout!r}')
    if load_interval <= 0:
        raise ValueError(f'load_interval must be positive, got {load_interval!r}')
    if chip_interval <= 0:
        raise ValueError(f'chip_interval must be positive, got {chip_interval!r}')
    if return_timeout <= 0:
        raise ValueError(f'return_timeout must be positive, got {return_timeout!r}')
    if return_interval <= 0:
        raise ValueError(f'return_interval must be positive, got {return_interval!r}')
    if return_attempts < 1:
        raise ValueError(f'return_attempts must be positive, got {return_attempts!r}')
    if settle < 0:
        raise ValueError(f'settle must not be negative, got {settle!r}')

    frame = snapshot if snapshot is not None else _capture(capture)
    frame, settled, entry_sweep = _settle_surface(
        controller,
        capture,
        corpus,
        frame,
        templates=templates,
        timeout=load_timeout,
        interval=load_interval,
        settle=settle,
        clock=clock,
        sleep=sleep,
        logger=log,
    )
    dismissals: list[DismissReport] = []
    if entry_sweep is not None:
        dismissals.append(entry_sweep)
    before_evidence = _evidence(
        frame,
        entry.title,
        subtitle_patterns=entry.card_patterns,
    )
    row, action, fresh_badge = find_task_row(
        frame,
        entry.surface_label,
        subtitle_patterns=entry.card_patterns,
    )
    progress_before = fresh_badge if fresh_badge is not None else entry.progress

    if not settled:
        return _finish_failed(
            controller,
            capture,
            corpus,
            navigate,
            spec,
            entry,
            done_before,
            limit,
            verification='not_settled',
            detail='the task surface never stopped loading; no action was tapped',
            before=before_evidence,
            progress_before=progress_before,
            dismissals=dismissals,
            route=route,
            templates=templates,
            return_timeout=return_timeout,
            return_interval=return_interval,
            return_attempts=return_attempts,
            settle=settle,
            clock=clock,
            sleep=sleep,
            logger=log,
        )

    if is_non_app_surface(frame) and warm_start is not None:
        # The same forced warm start is needed when a dispatch begins on the
        # launcher, before the normal arrival/recovery path is reached.
        warm_start()

    if not _is_task_surface(frame):
        return _finish_failed(
            controller,
            capture,
            corpus,
            navigate,
            spec,
            entry,
            done_before,
            limit,
            verification='task_surface_unavailable',
            detail=f'{entry.title!r} is not on a task surface in this frame',
            before=before_evidence,
            progress_before=progress_before,
            dismissals=dismissals,
            route=route,
            templates=templates,
            return_timeout=return_timeout,
            return_interval=return_interval,
            return_attempts=return_attempts,
            settle=settle,
            clock=clock,
            sleep=sleep,
            logger=log,
        )

    if row is None:

        def _live_row(candidate: Snapshot) -> tuple[Row, TextBox, ProgressBadge | None] | None:
            found_row, found_action, found_badge = find_task_row(
                candidate,
                entry.surface_label,
                subtitle_patterns=entry.card_patterns,
            )
            if found_row is None or found_action is None:
                return None
            return found_row, found_action, found_badge

        def _restore_scroll(restore: Snapshot, moves: int) -> None:
            for _ in range(moves):
                try:
                    controller.swipe(
                        (
                            restore.width / 2.0,
                            restore.height * (SCROLL_START_FRACTION - SCROLL_VIEWPORT_FRACTION),
                        ),
                        (restore.width / 2.0, restore.height * SCROLL_START_FRACTION),
                        why=f'browse {spec.key}: restore the task list after the row search',
                        label='scroll restore',
                    )
                except InputError:
                    # Cleanup is best-effort: a restore failure must not replace
                    # the row-vanished result with an executor exception.
                    return
                if settle:
                    sleep(settle)

        before_swipes = controller.swipe_count
        try:
            search = scroll_until_found(
                controller,
                lambda: _capture(capture),
                _live_row,
                initial=frame,
                after_swipe=(lambda: sleep(settle)) if settle else None,
                why=f'browse {spec.key}: scroll to the task row',
            )
        except InputError:
            # The failed device call may have delivered the gesture before it
            # raised, so its effect is unknown. Restore every counted swipe;
            # one extra inverse swipe is safer than leaving the roster hidden.
            attempted = controller.swipe_count - before_swipes
            _restore_scroll(frame, max(0, attempted))
            search = None
        if search is not None and search.found and search.target is not None:
            row, action, fresh_badge = search.target
            frame = search.last
            if fresh_badge is not None:
                progress_before = fresh_badge
        elif search is not None:
            # The engine keeps the original roster after a skip, so leaving the
            # page scrolled would hide rows that were visible before this search
            # and turn one stale entry into a cascade of false row_vanished
            # results. Reverse only the attempts that moved the surface: the
            # stable/no-op frame that ended a search must not be reversed into a
            # pull-to-refresh gesture.
            moved = sum(1 for attempt in search.attempts if attempt.difference > STABLE_FRAME_MAX_DIFFERENCE)
            _restore_scroll(search.last, moved)

    if row is None or action is None:
        status = 'row_vanished' if row is None else 'row_complete'
        detail = (
            f'{entry.title!r} is absent from the frame; the roster entry is stale'
            if row is None
            else f'{entry.title!r} has no action left; the app already considers it finished'
        )
        result = _skipped(
            spec,
            entry.title,
            done_before,
            limit,
            verification=status,
            detail=detail,
            before=before_evidence,
            progress_before=progress_before,
        )
        _log_result(log, result)
        return result

    if progress_before is None:
        progress_before = entry.progress

    taps: list[TapRecord] = []
    presses = 0
    arrival: Arrival | None = None
    chip_wait = ChipWait(status=ChipStatus.NOT_WAITED)
    collect_tap: TapRecord | None = None
    stop: str | None = None
    current = frame

    try:
        while presses < MAX_PRESSES:
            if app_foreground is not None and app_foreground() is False:
                # The roster may have refreshed while OCR was running. Prove the
                # app is still foregrounded before issuing the stored decision's
                # tap; recover first when it is not.
                if record_foreground_loss is not None:
                    record_foreground_loss(spec.key, current)
                arrival = Arrival(
                    snapshot=current,
                    arrived=False,
                    on_task_list=is_boost_page(current),
                    on_coin_page=_on_coins_page(current),
                    elapsed=0.0,
                    left_app=True,
                    app_foreground=False,
                    evidence=_evidence(
                        current,
                        entry.title,
                        subtitle_patterns=entry.card_patterns,
                    ),
                )
                break
            _, press_action, _ = find_task_row(
                current,
                entry.surface_label,
                subtitle_patterns=entry.card_patterns,
            )
            if press_action is None:
                break
            taps.append(
                controller.tap_box(
                    press_action,
                    why=f'browse {spec.key}: open the task page (press {presses + 1} of {MAX_PRESSES})',
                    label=press_action.text,
                ),
            )
            presses += 1

            sweep, stop = _sweep(
                controller,
                capture,
                corpus,
                templates=templates,
                settle=settle,
                clock=clock,
                sleep=sleep,
                logger=log,
            )
            if sweep is not None:
                dismissals.append(sweep)
            if stop is not None:
                break

            current = sweep.frames[-1].snapshot if sweep is not None and sweep.frames else _capture(capture)
            arrival = _wait_for_arrival(
                controller,
                capture,
                corpus,
                current,
                templates=templates,
                timeout=arrival_timeout,
                interval=load_interval,
                settle=settle,
                clock=clock,
                sleep=sleep,
                logger=log,
                title=entry.title,
                subtitle_patterns=entry.card_patterns,
                task_key=spec.key,
                app_foreground=app_foreground,
                record_foreground_loss=record_foreground_loss,
            )
            current = arrival.snapshot
            if arrival.dismiss is not None:
                dismissals.append(arrival.dismiss)
            if arrival.stop is not None:
                stop = arrival.stop
                break
            if arrival.arrived or arrival.on_coin_page or arrival.left_app or arrival.never_rendered:
                break

        if stop is None and arrival is not None and arrival.arrived:
            if find_timer_chip(arrival.snapshot) is None:
                # A destination header can paint before its dwell chip. The
                # arrival frame is not a chip-less page yet; poll the arrival
                # bound for the chip before the chip wait decides it was absent.
                deadline = clock() + arrival_timeout
                while find_timer_chip(arrival.snapshot) is None:
                    now = clock()
                    if now >= deadline:
                        break
                    sleep(min(load_interval, max(0.0, deadline - now)))
                    arrival = replace(arrival, snapshot=_capture(capture))

            chip_wait = wait_for_timer_chip(
                capture,
                timeout=max(0.0, spec.wait_seconds),
                interval=chip_interval,
                initial=arrival.snapshot,
                surface=_destination_surface(),
                surface_lost_after=SURFACE_LOST_FRAMES,
                clock=clock,
                sleep=sleep,
            )
            if chip_wait.status is ChipStatus.TIMED_OUT:
                _warn(
                    log,
                    'browse_chip_timeout',
                    key=spec.key,
                    detail='the countdown was still running at the catalogue bound',
                )
            elif chip_wait.status is ChipStatus.ABSENT:
                _warn(
                    log,
                    'browse_chip_absent',
                    key=spec.key,
                    detail='the destination page showed no timer chip; verification decides',
                )

            if chip_wait.ready:
                # The chip can clear while the app is being covered or sent to
                # the launcher. A cleared chip is not completion if the frame is
                # no longer AliExpress. When the package probe is unreadable,
                # fall back to the measured clock/date frame.
                probe = app_foreground() if app_foreground is not None else None
                loss_frame = _capture(capture) if probe is not True else None
                left_app = probe is False or (loss_frame is not None and is_non_app_surface(loss_frame))
                if left_app and loss_frame is not None:
                    if record_foreground_loss is not None:
                        record_foreground_loss(spec.key, loss_frame)
                    arrival = replace(
                        arrival,
                        snapshot=loss_frame,
                        arrived=False,
                        left_app=True,
                        app_foreground=probe,
                        evidence=_evidence(
                            loss_frame,
                            entry.title,
                            subtitle_patterns=entry.card_patterns,
                        ),
                    )

            if stop is None and not arrival.left_app and chip_wait.status is not ChipStatus.SURFACE_LOST:
                sweep, stop = _sweep(
                    controller,
                    capture,
                    corpus,
                    templates=templates,
                    settle=settle,
                    clock=clock,
                    sleep=sleep,
                    logger=log,
                )
                if sweep is not None:
                    dismissals.append(sweep)
                current = sweep.frames[-1].snapshot if sweep is not None and sweep.frames else _capture(capture)

            if stop is None and not arrival.left_app and chip_wait.status is not ChipStatus.SURFACE_LOST:
                control = find_collect_control(current)
                if control is not None:
                    collect_tap = controller.tap_box(
                        control,
                        why=f'browse {spec.key}: collect the reward the page offered',
                        label=control.text,
                    )
                    taps.append(collect_tap)
                    sweep, stop = _sweep(
                        controller,
                        capture,
                        corpus,
                        templates=templates,
                        settle=settle,
                        clock=clock,
                        sleep=sleep,
                        logger=log,
                    )
                    if sweep is not None:
                        dismissals.append(sweep)
                    current = sweep.frames[-1].snapshot if sweep is not None and sweep.frames else _capture(capture)

        if (
            arrival is not None
            and warm_start is not None
            and (
                arrival.left_app
                or (classify_surface(arrival.snapshot) is Surface.UNKNOWN and arrival.app_foreground is None)
            )
        ):
            # Screenshot evidence is sufficient to force a warm start. A probe
            # that returns None cannot separate an icon launcher from a real
            # unknown page, so the unknown destination is still accepted, but
            # the return route must not cold-link into the empty-boost state.
            # A readable True needs no relaunch and keeps the 10-second settle
            # off ordinary uncatalogued destinations.
            warm_start()

        return_state = return_to_coins_page(
            controller,
            capture,
            corpus,
            navigate,
            snapshot=current,
            templates=templates,
            route=route,
            timeout=return_timeout,
            interval=return_interval,
            attempts=return_attempts,
            settle=settle,
            force_reentry=arrival is not None and arrival.left_app,
            clock=clock,
            sleep=sleep,
            logger=log,
        )
        if not return_state.returned:
            return _result(
                spec,
                entry.title,
                BrowseOutcome.FAILED,
                verification='return_failed',
                detail='the shortcut route did not prove the coins page; the run is not reported complete',
                limit=limit,
                done_before=done_before,
                done_after=state.count(spec.key),
                wait_seconds=spec.wait_seconds,
                progress_before=progress_before,
                before=before_evidence,
                presses=presses,
                taps=taps,
                collect=collect_tap,
                chip=chip_wait,
                arrival=arrival,
                return_state=return_state,
                dismissals=dismissals,
                stop=stop,
                logger=log,
            )

        if chip_wait.status is ChipStatus.SURFACE_LOST:
            # The destination was replaced while the dwell was still running. A
            # waiting executor must fail this task on the lost surface, not keep
            # polling a foreign frame or claim the tap as completion (#218).
            lost_frame = chip_wait.frame if chip_wait.frame is not None else current
            return _result(
                spec,
                entry.title,
                BrowseOutcome.FAILED,
                verification='surface_lost',
                detail=_surface_lost_detail(
                    entry.title,
                    _expected_surface_name(spec),
                    lost_frame,
                    chip_wait.missed_surfaces,
                ),
                limit=limit,
                done_before=done_before,
                done_after=state.count(spec.key),
                wait_seconds=spec.wait_seconds,
                progress_before=progress_before,
                before=before_evidence,
                after=_evidence(
                    lost_frame,
                    entry.title,
                    subtitle_patterns=entry.card_patterns,
                ),
                presses=presses,
                taps=taps,
                collect=collect_tap,
                chip=chip_wait,
                arrival=arrival,
                return_state=return_state,
                dismissals=dismissals,
                stop=stop,
                logger=log,
            )

        if stop is None and arrival is not None and arrival.never_rendered:
            # The app opened a loading page and never produced the destination.
            # That is not evidence about the family, so it must not be recorded
            # as a failed attempt or charged against its day (#202).
            evidence = arrival.evidence or _evidence(
                arrival.snapshot,
                entry.title,
                subtitle_patterns=entry.card_patterns,
            )
            read = ', '.join(repr(label) for label in evidence.labels[:6]) or 'no readable labels'
            states = ' -> '.join(arrival.history) or 'no observations'
            detail = (
                f'the page opened by GO never rendered after {arrival.elapsed:.1f}s '
                f'(route={route.value}, states={states}, read={read}); no task attempt was consumed'
            )
            return _result(
                spec,
                entry.title,
                BrowseOutcome.SURFACE_INCOMPLETE,
                verification=PAGE_DID_NOT_LOAD,
                detail=detail,
                limit=limit,
                done_before=done_before,
                done_after=state.count(spec.key),
                wait_seconds=spec.wait_seconds,
                progress_before=progress_before,
                before=before_evidence,
                after=evidence,
                presses=presses,
                taps=taps,
                collect=collect_tap,
                chip=chip_wait,
                arrival=arrival,
                return_state=return_state,
                dismissals=dismissals,
                stop=stop,
                logger=log,
            )

        if arrival is not None and arrival.left_app:
            # A row missing after recovery may simply be roster rotation, so it
            # must not become row_gone completion. A launcher frame proves the
            # app left; it never proves the task's action completed.
            return _result(
                spec,
                entry.title,
                BrowseOutcome.FAILED,
                verification=('foreground_lost_pre_action' if presses == 0 else 'foreground_lost_after_action'),
                detail=(
                    'the app was not in the foreground before GO; no tap was issued and the coins page was recovered'
                    if presses == 0
                    else 'the app left the foreground after GO; the coins page was recovered without claiming completion'
                ),
                limit=limit,
                done_before=done_before,
                done_after=state.count(spec.key),
                wait_seconds=spec.wait_seconds,
                progress_before=progress_before,
                before=before_evidence,
                after=_evidence(
                    return_state.snapshot,
                    entry.title,
                    subtitle_patterns=entry.card_patterns,
                )
                if return_state.snapshot is not None
                else None,
                presses=presses,
                taps=taps,
                collect=collect_tap,
                chip=chip_wait,
                arrival=arrival,
                return_state=return_state,
                dismissals=dismissals,
                stop=stop,
                logger=log,
            )

        if stop == REDEEM_INTERSTITIAL:
            return _result(
                spec,
                entry.title,
                BrowseOutcome.FAILED,
                verification='redeem_interstitial',
                detail='the unclosable reward interstitial appeared; the run stops without claiming a completion',
                limit=limit,
                done_before=done_before,
                done_after=state.count(spec.key),
                wait_seconds=spec.wait_seconds,
                progress_before=progress_before,
                before=before_evidence,
                presses=presses,
                taps=taps,
                collect=collect_tap,
                chip=chip_wait,
                arrival=arrival,
                return_state=return_state,
                dismissals=dismissals,
                stop=stop,
                logger=log,
            )

        verdict, verify_sweep, verify_return = _verify_completion(
            controller,
            capture,
            corpus,
            navigate,
            entry.title,
            progress_before,
            return_state.snapshot if return_state is not None else None,
            subtitle_patterns=entry.card_patterns,
            templates=templates,
            route=route,
            timeout=load_timeout,
            return_timeout=return_timeout,
            return_interval=return_interval,
            return_attempts=return_attempts,
            interval=load_interval,
            settle=settle,
            clock=clock,
            sleep=sleep,
            logger=log,
        )
        if verify_sweep is not None:
            dismissals.append(verify_sweep)
        if verify_return is not None:
            return_state = return_state.merged(verify_return)
            if not return_state.returned:
                return _result(
                    spec,
                    entry.title,
                    BrowseOutcome.FAILED,
                    verification='return_failed',
                    detail='the verification surface was read but the run could not return to the coins page',
                    limit=limit,
                    done_before=done_before,
                    done_after=state.count(spec.key),
                    wait_seconds=spec.wait_seconds,
                    progress_before=progress_before,
                    progress_after=verdict.badge,
                    before=before_evidence,
                    after=verdict.evidence,
                    presses=presses,
                    taps=taps,
                    collect=collect_tap,
                    chip=chip_wait,
                    arrival=arrival,
                    return_state=return_state,
                    dismissals=dismissals,
                    stop=stop,
                    logger=log,
                )

        if spec.key == 'recently_viewed' and verdict.status == 'row_gone' and not chip_wait.ready:
            # This family has no badge and rotates: a missing row without a
            # cleared chip cannot distinguish completion from a roster refresh.
            verdict = _Verdict(
                status='chip_not_cleared',
                decisive=False,
                detail=(
                    f'{entry.title!r} disappeared without a cleared dwell chip '
                    f'({chip_wait.status.value}); rotation is not completion'
                ),
                badge=verdict.badge,
                evidence=verdict.evidence,
            )

        if verdict.decisive:
            state.record(spec.key)
            return _result(
                spec,
                entry.title,
                BrowseOutcome.COMPLETED,
                verification=verdict.status,
                detail=verdict.detail,
                limit=limit,
                done_before=done_before,
                done_after=state.count(spec.key),
                wait_seconds=spec.wait_seconds,
                progress_before=progress_before,
                progress_after=verdict.badge,
                before=before_evidence,
                after=verdict.evidence,
                presses=presses,
                taps=taps,
                collect=collect_tap,
                chip=chip_wait,
                arrival=arrival,
                return_state=return_state,
                dismissals=dismissals,
                stop=stop,
                recorded=True,
                logger=log,
            )

        return _result(
            spec,
            entry.title,
            BrowseOutcome.FAILED,
            verification=verdict.status,
            detail=verdict.detail,
            limit=limit,
            done_before=done_before,
            done_after=state.count(spec.key),
            wait_seconds=spec.wait_seconds,
            progress_before=progress_before,
            progress_after=verdict.badge,
            before=before_evidence,
            after=verdict.evidence,
            presses=presses,
            taps=taps,
            collect=collect_tap,
            chip=chip_wait,
            arrival=arrival,
            return_state=return_state,
            dismissals=dismissals,
            stop=stop,
            logger=log,
        )
    except RunAborted, RunInterrupted:
        raise
    except Exception:
        # A popup the corpus cannot close, or a navigation that raised, must not
        # leave the app on a shopping page. The original exception still wins.
        _return_quietly(
            controller,
            capture,
            corpus,
            navigate,
            templates=templates,
            route=route,
            timeout=return_timeout,
            interval=return_interval,
            attempts=return_attempts,
            settle=settle,
            clock=clock,
            sleep=sleep,
            logger=log,
        )
        raise


def _allowed_spec(entry: RosterEntry) -> AllowedTaskSpec:
    """Return the entry's allowed spec, refusing anything the dispatch point missed."""
    spec = entry.spec
    if not entry.allowed or spec is None or entry.dispatch_target is None:
        reason = entry.reason or 'no allowed action is exposed'
        raise TaskError(f'{entry.title!r} is not dispatchable: {reason}')
    if spec.category is not TaskCategory.BROWSE_WAIT:
        raise TaskError(f'{entry.title!r} is {spec.category.value!r}, not a browse_wait task')
    authorization_of(entry)
    return spec


def _skipped(
    spec: AllowedTaskSpec,
    title: str,
    done: int,
    limit: int,
    *,
    verification: str,
    detail: str,
    before: FrameEvidence | None = None,
    progress_before: ProgressBadge | None = None,
) -> BrowseResult:
    return BrowseResult(
        key=spec.key,
        title=title,
        outcome=BrowseOutcome.SKIPPED,
        verification=verification,
        detail=detail,
        limit=limit,
        done_today_before=done,
        done_today_after=done,
        wait_seconds=spec.wait_seconds,
        progress_before=progress_before,
        before=before,
    )


def _finish_failed(
    controller: Controller,
    capture: CaptureSource,
    corpus: PopupCorpus,
    navigate: RouteFirer,
    spec: AllowedTaskSpec,
    entry: RosterEntry,
    done_before: int,
    limit: int,
    *,
    verification: str,
    detail: str,
    before: FrameEvidence,
    progress_before: ProgressBadge | None,
    dismissals: Sequence[DismissReport],
    route: SurfaceRoute,
    templates: TemplateStore | None,
    return_timeout: float,
    return_interval: float,
    return_attempts: int,
    settle: float,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
    logger: logging.Logger,
) -> BrowseResult:
    """End an early failure on the coins page and build its result."""
    return_state = return_to_coins_page(
        controller,
        capture,
        corpus,
        navigate,
        snapshot=None,
        templates=templates,
        route=route,
        timeout=return_timeout,
        interval=return_interval,
        attempts=return_attempts,
        settle=settle,
        clock=clock,
        sleep=sleep,
        logger=logger,
    )
    if not return_state.returned:
        verification = 'return_failed'
        detail = f'{detail}; the shortcut route did not prove the coins page'
    result = BrowseResult(
        key=spec.key,
        title=entry.title,
        outcome=BrowseOutcome.FAILED,
        verification=verification,
        detail=detail,
        limit=limit,
        done_today_before=done_before,
        done_today_after=done_before,
        wait_seconds=spec.wait_seconds,
        progress_before=progress_before,
        before=before,
        return_state=return_state,
        dismissals=tuple(dismissals),
    )
    _log_result(logger, result)
    return result


def _result(
    spec: AllowedTaskSpec,
    title: str,
    outcome: BrowseOutcome,
    *,
    verification: str,
    detail: str,
    limit: int,
    done_before: int,
    done_after: int,
    wait_seconds: float,
    progress_before: ProgressBadge | None,
    progress_after: ProgressBadge | None = None,
    before: FrameEvidence | None = None,
    after: FrameEvidence | None = None,
    presses: int = 0,
    taps: Sequence[TapRecord] = (),
    collect: TapRecord | None = None,
    chip: ChipWait | None = None,
    arrival: Arrival | None = None,
    return_state: ReturnResult | None = None,
    dismissals: Sequence[DismissReport] = (),
    stop: str | None = None,
    recorded: bool = False,
    logger: logging.Logger,
) -> BrowseResult:
    result = BrowseResult(
        key=spec.key,
        title=title,
        outcome=outcome,
        verification=verification,
        detail=detail,
        limit=limit,
        done_today_before=done_before,
        done_today_after=done_after,
        wait_seconds=wait_seconds,
        progress_before=progress_before,
        progress_after=progress_after,
        before=before,
        after=after,
        presses=presses,
        taps=tuple(taps),
        collect=collect,
        chip=chip,
        arrival=arrival,
        return_state=return_state,
        dismissals=tuple(dismissals),
        stop=stop,
        recorded=recorded,
    )
    _log_result(logger, result)
    return result


def _settle_surface(
    controller: Controller,
    capture: CaptureSource,
    corpus: PopupCorpus,
    frame: Snapshot,
    *,
    templates: TemplateStore | None,
    timeout: float,
    interval: float,
    settle: float,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
    logger: logging.Logger,
) -> tuple[Snapshot, bool, DismissReport | None]:
    """Resolve loading and popups before a row is read or pressed."""
    deadline = clock() + timeout
    dismiss: DismissReport | None = None
    while True:
        state = classify(frame).state
        if is_non_app_surface(frame):
            # A fresh dispatch that starts on the launcher is not a loading app
            # page. Let the caller take its guaranteed shortcut return now.
            return frame, True, dismiss
        if state is ScreenState.LOADING:
            remaining = deadline - clock()
            if remaining <= 0:
                return frame, False, dismiss
            waiting = wait_for_text_gone(
                capture,
                _is_loading,
                timeout=remaining,
                interval=interval,
                initial=frame,
                clock=clock,
                sleep=sleep,
            )
            frame = waiting.frame
            if waiting.timed_out:
                return frame, False, dismiss
            continue
        if state is ScreenState.POPUP:
            now = clock()
            if now >= deadline:
                return frame, False, dismiss
            report, stop = _sweep(
                controller,
                capture,
                corpus,
                templates=templates,
                settle=settle,
                clock=clock,
                sleep=sleep,
                logger=logger,
            )
            dismiss = report
            if stop is not None:
                return frame, False, dismiss
            frame = report.frames[-1].snapshot if report is not None and report.frames else _capture(capture)
            continue
        return frame, True, dismiss


def _wait_for_arrival(
    controller: Controller,
    capture: CaptureSource,
    corpus: PopupCorpus,
    frame: Snapshot,
    *,
    templates: TemplateStore | None,
    timeout: float,
    interval: float,
    settle: float,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
    logger: logging.Logger,
    title: str,
    subtitle_patterns: Sequence[str] = (),
    task_key: str,
    app_foreground: Callable[[], bool | None] | None = None,
    record_foreground_loss: Callable[[str, Snapshot], None] | None = None,
) -> Arrival:
    """Poll until the task list is left for a settled destination page.

    A chip on the frame is definitive. Otherwise the task list is the boost page;
    the coin page is a bounced tap, not a destination. Every other settled app
    page (including an unknown feed) is allowed to be the destination, because
    the executor must not need to understand the shopping surface to wait on it.

    A measured clock/date frame, or an unknown frame whose package probe says
    another app owns the foreground, is not a destination. It ends the wait
    immediately and is recorded as ``left_app`` so the caller re-enters through
    the shortcut route before attempting verification (#116).
    """
    started = clock()
    deadline = started + timeout
    history: list[str] = []
    dismiss: DismissReport | None = None
    current = frame

    while True:
        classification = classify(current)
        history.append(classification.state.value)
        surface = classify_surface(current)
        foreground: bool | None = None
        left_app = surface is Surface.NON_APP
        if not left_app and surface is Surface.UNKNOWN and app_foreground is not None:
            foreground = app_foreground()
            left_app = foreground is False
        if left_app:
            if record_foreground_loss is not None:
                record_foreground_loss(task_key, current)
            return Arrival(
                snapshot=current,
                arrived=False,
                on_task_list=False,
                on_coin_page=False,
                elapsed=max(0.0, clock() - started),
                history=tuple(history),
                dismiss=dismiss,
                left_app=True,
                app_foreground=foreground,
                evidence=_evidence(current, title, subtitle_patterns=subtitle_patterns),
            )

        if find_timer_chip(current) is not None:
            return Arrival(
                snapshot=current,
                arrived=True,
                on_task_list=is_boost_page(current),
                on_coin_page=_on_coins_page(current),
                elapsed=max(0.0, clock() - started),
                history=tuple(history),
                dismiss=dismiss,
                app_foreground=foreground,
            )

        if classification.state is ScreenState.POPUP:
            report, stop = _sweep(
                controller,
                capture,
                corpus,
                templates=templates,
                settle=settle,
                clock=clock,
                sleep=sleep,
                logger=logger,
            )
            dismiss = report
            if stop is not None:
                return Arrival(
                    snapshot=current,
                    arrived=False,
                    on_task_list=is_boost_page(current),
                    on_coin_page=_on_coins_page(current),
                    elapsed=max(0.0, clock() - started),
                    history=tuple(history),
                    dismiss=dismiss,
                    stop=stop,
                )
            current = report.frames[-1].snapshot if report is not None and report.frames else _capture(capture)
            continue

        if classification.state is not ScreenState.LOADING:
            on_list = is_boost_page(current)
            on_coin = _on_coins_page(current)
            if not on_list and not on_coin:
                return Arrival(
                    snapshot=current,
                    arrived=True,
                    on_task_list=False,
                    on_coin_page=False,
                    elapsed=max(0.0, clock() - started),
                    history=tuple(history),
                    dismiss=dismiss,
                    app_foreground=foreground,
                )
            if on_coin:
                return Arrival(
                    snapshot=current,
                    arrived=False,
                    on_task_list=False,
                    on_coin_page=True,
                    elapsed=max(0.0, clock() - started),
                    history=tuple(history),
                    dismiss=dismiss,
                    app_foreground=foreground,
                    evidence=_evidence(current, title, subtitle_patterns=subtitle_patterns),
                )

        now = clock()
        if now >= deadline:
            return Arrival(
                snapshot=current,
                arrived=False,
                on_task_list=is_boost_page(current),
                on_coin_page=_on_coins_page(current),
                elapsed=max(0.0, clock() - started),
                history=tuple(history),
                dismiss=dismiss,
                app_foreground=foreground,
                evidence=_evidence(current, title, subtitle_patterns=subtitle_patterns),
            )
        sleep(min(interval, max(0.0, deadline - now)))
        current = _capture(capture)


def _verify_completion(
    controller: Controller,
    capture: CaptureSource,
    corpus: PopupCorpus,
    navigate: RouteFirer,
    title: str,
    before: ProgressBadge | None,
    frame: Snapshot | None,
    *,
    subtitle_patterns: Sequence[str] = (),
    templates: TemplateStore | None,
    route: SurfaceRoute,
    timeout: float,
    return_timeout: float,
    return_interval: float,
    return_attempts: int,
    interval: float,
    settle: float,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
    logger: logging.Logger,
) -> tuple[_Verdict, DismissReport | None, ReturnResult | None]:
    """Read the row on the returned coin page, then re-open the list if needed.

    The coin page's inline row is an opportunistic positive signal: when it shows
    a changed badge the executor does not need to navigate again. Its *absence*
    is not proof, because the plain/shortcut coin page may render no task rows at
    all. In that case the boost list is re-opened and read; after that read the
    run returns to the coins page once more.

    A paid row can remain rendered for a moment after the chip clears. If the
    first boost read still shows the unchanged row, the executor re-enters the
    list exactly once through the measured route and judges that settled read
    instead of recording a paid task as failed.
    """
    current = frame if frame is not None else _capture(capture)
    first = _verdict(current, title, before, trusted=False, subtitle_patterns=subtitle_patterns)
    if first.decisive:
        return first, None, None

    opened = None
    opened_dismiss: DismissReport | None = None
    refresh_return: ReturnResult | None = None
    for attempt in range(2):
        try:
            opened = open_boost_list(
                controller,
                capture,
                corpus,
                templates=templates,
                timeout=timeout,
                interval=interval,
                settle=settle,
                clock=clock,
                sleep=sleep,
                logger=logger,
            )
        except (StateTimeout, PopupUnclosable) as exc:
            # The earlier refresh proved the coins page only before this open.
            # Clean up from the current screen; merge the earlier return as
            # history, never as evidence that the app is already back.
            final = return_to_coins_page(
                controller,
                capture,
                corpus,
                navigate,
                snapshot=None,
                templates=templates,
                route=route,
                timeout=return_timeout,
                interval=return_interval,
                attempts=return_attempts,
                settle=settle,
                clock=clock,
                sleep=sleep,
                logger=logger,
            )
            if refresh_return is not None:
                final = refresh_return.merged(final)
            verdict = _Verdict(
                status='no_observation',
                decisive=False,
                detail=f'the boost list could not be read for verification: {exc}',
                badge=None,
                evidence=_evidence(current, title, subtitle_patterns=subtitle_patterns),
            )
            return verdict, opened_dismiss, final

        trusted = _trusted_surface(opened)
        verdict = _verdict(
            opened.snapshot,
            title,
            before,
            trusted=trusted,
            subtitle_patterns=subtitle_patterns,
        )
        opened_dismiss = _merge_dismiss_reports(opened_dismiss, opened.dismiss)

        if attempt > 0 or verdict.status not in ('no_change', 'progress_unchanged', 'action_gone') or not trusted:
            break

        # A paid task can leave its row rendered for a moment after the chip
        # clears. Re-enter once through the measured route and read the settled
        # list again before calling the unchanged row a failure.
        refresh_return = return_to_coins_page(
            controller,
            capture,
            corpus,
            navigate,
            snapshot=opened.snapshot,
            templates=templates,
            route=route,
            timeout=return_timeout,
            interval=return_interval,
            attempts=return_attempts,
            settle=settle,
            clock=clock,
            sleep=sleep,
            logger=logger,
        )
        if not refresh_return.returned:
            return verdict, opened_dismiss, refresh_return

    assert opened is not None
    if verdict.status == 'action_gone' and trusted:
        # An actionless card is only a claim once two settled reads agree
        # (#195). The row itself is still present on the populated list, so this
        # is a claimed row rather than the row-gone signal reserved for a
        # complete list that no longer shows it.
        proof = f'badge {verdict.badge.text!r}' if verdict.badge is not None else 'no progress badge'
        verdict = _Verdict(
            status='row_claimed',
            decisive=True,
            detail=f'{title!r} reads as claimed on the sheet ({proof}; no action on two settled reads)',
            badge=verdict.badge,
            evidence=verdict.evidence,
        )
    if _on_coins_page(opened.snapshot):
        # The inline route was already on the coins page; no second entry.
        return verdict, opened_dismiss, refresh_return

    final = return_to_coins_page(
        controller,
        capture,
        corpus,
        navigate,
        snapshot=opened.snapshot,
        templates=templates,
        route=route,
        timeout=return_timeout,
        interval=return_interval,
        attempts=return_attempts,
        settle=settle,
        clock=clock,
        sleep=sleep,
        logger=logger,
    )
    if refresh_return is not None:
        final = refresh_return.merged(final)
    return verdict, opened_dismiss, final


def _merge_dismiss_reports(
    first: DismissReport | None,
    second: DismissReport | None,
) -> DismissReport | None:
    """Keep both sweeps when verification re-enters the list once."""
    if first is None:
        return second
    if second is None:
        return first
    return replace(
        first,
        closed=first.closed + second.closed,
        attempts=first.attempts + second.attempts,
        frames=first.frames + second.frames,
        remaining=second.remaining,
        stop=second.stop,
        final=second.final,
        dry_run=first.dry_run or second.dry_run,
        unclosed=first.unclosed + second.unclosed,
    )


def _verdict(
    snapshot: Snapshot,
    title: str,
    before: ProgressBadge | None,
    *,
    trusted: bool,
    subtitle_patterns: Sequence[str] = (),
) -> _Verdict:
    """Turn one frame into a completion verdict, strongest signal first."""
    row, action, badge = find_task_row(snapshot, title, subtitle_patterns=subtitle_patterns)
    evidence = _evidence(snapshot, title, subtitle_patterns=subtitle_patterns)

    if badge is not None and before is not None and badge.completed > before.completed:
        return _Verdict(
            status='progress_advanced',
            decisive=True,
            detail=f'{title!r} advanced from {before.text!r} to {badge.text!r}',
            badge=badge,
            evidence=evidence,
        )
    if badge is not None and before is None and badge.complete:
        return _Verdict(
            status='progress_complete',
            decisive=True,
            detail=f'{title!r} is complete at {badge.text!r}',
            badge=badge,
            evidence=evidence,
        )
    if row is not None and action is None and row_has_claimed_marker(row):
        # The row itself carries the positive evidence: a drawn check, a
        # ``Claimed`` word or a completed progress badge. A live action always
        # outranks a claim marker (#195), so a frame drawing both is not settled
        # here; it falls through to the unchanged/progress checks below.
        proof = f'badge {badge.text!r}' if badge is not None and badge.complete else 'the claimed marker'
        return _Verdict(
            status='row_claimed',
            decisive=True,
            detail=f'{title!r} reads as claimed on the sheet ({proof})',
            badge=badge,
            evidence=evidence,
        )
    if row is None:
        # Absence is only proof on the full boost list. The inline coin-page
        # rows are a conditional subset, so a missing row there proves nothing.
        if trusted and is_boost_page(snapshot) and has_task_rows(snapshot):
            return _Verdict(
                status='row_gone',
                decisive=True,
                detail=f'{title!r} is gone from the populated boost list',
                badge=badge,
                evidence=evidence,
            )
        return _Verdict(
            status='no_observation',
            decisive=False,
            detail=row_not_found_detail(title, snapshot),
            badge=badge,
            evidence=evidence,
        )
    if action is None and trusted:
        return _Verdict(
            status='action_gone',
            decisive=True,
            detail=f'{title!r} no longer offers an action',
            badge=badge,
            evidence=evidence,
        )
    # Each verification names the fact that was established and carries the
    # values behind it. An unread badge is not an unchanged badge: without an
    # observed value there is no progress_unchanged, only no_change.
    if before is not None and badge is not None:
        return _Verdict(
            status='progress_unchanged',
            decisive=False,
            detail=progress_unchanged_detail(title, before, badge),
            badge=badge,
            evidence=evidence,
        )
    if before is not None:
        expected = min(before.completed + 1, before.total)
        return _Verdict(
            status='no_change',
            decisive=False,
            detail=(
                f'{title!r} is still present but its badge could not be read: '
                f'expected {expected}/{before.total}, saw unreadable'
            ),
            badge=badge,
            evidence=evidence,
        )
    return _Verdict(
        status='no_change',
        decisive=False,
        detail=f'{title!r} is still present with an unchanged badge or action',
        badge=badge,
        evidence=evidence,
    )


def _trusted_surface(opened: BoostList) -> bool:
    """Whether the opened surface is a task list whose missing row means something.

    The four-row inline summary is an entry point, so its missing or action-less
    rows cannot prove a task was completed.
    """
    if opened.empty or is_empty_boost(opened.snapshot):
        return False
    return is_task_surface(opened.snapshot) and has_task_rows(opened.snapshot)


def _is_task_surface(snapshot: Snapshot) -> bool:
    """Whether a frame is the task list the roster was read from.

    Delegates to the shared surface classifier so the new four-row inline
    summary is never mistaken for a dispatchable list (issue #183).
    """
    return is_task_surface(snapshot)


def _is_loading(snapshot: Snapshot) -> bool:
    """The predicate the settle wait polls: the frame is still rendering."""
    return classify(snapshot).state is ScreenState.LOADING


def _is_coin_page(snapshot: Snapshot) -> bool:
    return is_coin_page(snapshot)


def _on_coins_page(snapshot: Snapshot) -> bool:
    """The coin page itself, not the boost sheet drawn over it.

    The ``Coins boost`` sheet leaves the coin-page markers visible underneath in
    OCR, so marker presence alone would call the sheet the coin page. The sheet's
    own header is the discriminator: the run is not finished until the header is
    gone and the coin page is the top surface.
    """
    return _is_coin_page(snapshot) and not is_boost_page(snapshot)


def _evidence(
    snapshot: Snapshot,
    title: str,
    *,
    subtitle_patterns: Sequence[str] = (),
) -> FrameEvidence:
    row, action, badge = find_task_row(snapshot, title, subtitle_patterns=subtitle_patterns)
    return FrameEvidence(
        surface=classify_surface(snapshot).value,
        row=row.text if row is not None else None,
        badge=badge.text if badge is not None else None,
        action=action.text if action is not None else None,
        labels=tuple(box.text for box in snapshot.boxes),
    )


def _row_has(row: Row, labels: Sequence[str]) -> bool:
    return any(similarity(label, box.text) >= DEFAULT_MIN_SCORE for label in labels for box in row.boxes)


def _sweep(
    controller: Controller,
    capture: CaptureSource,
    corpus: PopupCorpus,
    *,
    templates: TemplateStore | None,
    settle: float,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
    logger: logging.Logger,
) -> tuple[DismissReport | None, str | None]:
    """Run the one dismissal loop, treating the redeem interstitial as a stop."""
    try:
        report = dismiss_after(
            controller,
            capture,
            _without_boost_family(corpus),
            templates=templates,
            settle=settle,
            clock=clock,
            sleep=sleep,
            logger=logger,
        )
    except PopupUnclosable:
        frame = _capture(capture)
        if contains_text(frame, REDEEM_MARKER):
            return None, REDEEM_INTERSTITIAL
        raise
    return report, None


def _without_boost_family(corpus: PopupCorpus) -> PopupCorpus:
    """Remove the family whose anchor is the task list itself.

    The browse executor may sweep while a failed press leaves it on the boost
    page. That page carries the ``Coins boost`` anchor, so a full-corpus sweep
    would try to close the very list the run is working from. The discovery and
    sign-in executors exclude this family for the same reason.
    """
    families = tuple(family for family in corpus.families if family.family != 'coins_boost_sheet')
    if len(families) == len(corpus.families):
        return corpus
    return replace(corpus, families=families)


def _return_quietly(
    controller: Controller,
    capture: CaptureSource,
    corpus: PopupCorpus,
    navigate: RouteFirer,
    *,
    templates: TemplateStore | None,
    route: SurfaceRoute,
    timeout: float,
    interval: float,
    attempts: int,
    settle: float,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
    logger: logging.Logger,
) -> ReturnResult | None:
    """Best-effort return used while another exception is in flight."""
    try:
        return return_to_coins_page(
            controller,
            capture,
            corpus,
            navigate,
            templates=templates,
            route=route,
            timeout=timeout,
            interval=interval,
            attempts=attempts,
            settle=settle,
            clock=clock,
            sleep=sleep,
            logger=logger,
        )
    except RunAborted, RunInterrupted:
        raise
    except Exception as exc:
        _warn(logger, 'return_failed', detail=f'{type(exc).__name__}: {exc}')
        return None


def _capture(source: CaptureSource) -> Snapshot:
    if callable(source):
        return source()
    return source.capture()


def _warn(logger: logging.Logger, event: str, **fields: object) -> None:
    logger.warning(
        '%s',
        json.dumps({'event': event, **fields}, separators=(',', ':'), sort_keys=True),
    )


def _log_result(logger: logging.Logger, result: BrowseResult) -> None:
    logger.info(
        '%s',
        json.dumps({'event': 'browse_task', **result.as_dict()}, separators=(',', ':'), sort_keys=True),
    )
