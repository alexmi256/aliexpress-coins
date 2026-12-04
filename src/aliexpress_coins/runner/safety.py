"""Structural abort conditions for screens the run must not act on (issue #20).

The guard sits on the capture seam, so every executor frame is seen by the same
checks rather than each executor re-implementing them. Three conditions abort the
whole run:

* ``unexpected_screen`` — the *same* unrecognised or dead screen is captured
  three times in a row, during navigation or inside a task. A known screen
  resets the count, and the identity is the classifier state/surface plus a
  coarse layout/marker fingerprint, so OCR jitter does not reset it. The
  condition is "the same surface", not "three arbitrary failures". Inside a
  task the engine first spends its bounded recovery (three shortcut entries)
  and fails only that task when the coins page is proven again; if recovery
  fails, the run aborts with the original screen (#83).
* ``dangerous_control`` — a short buy / checkout / cart / redeem action label
  (a button caption, not the same vocabulary inside a sentence) is visible while
  a task is running. The app's fixed bottom navigation (``Home · Shop · BUY ·
  Cart · Account``) is chrome, not a task surface: when its labels prove the
  band is present, controls inside that band are excluded by place, so the
  literal ``BUY`` tab cannot abort the night. A known product detail page is a
  legitimate task destination, not a task surface: its unavoidable ``Add to
  cart`` / ``Buy now`` buttons are withheld from action and the executor retreats
  with BACK, so they do not abort the night (docs/07 §product detail). A
  headerless card page is ambiguous between the scrolled surprise grid and the
  app's lost feed; the surprise executor may have the guard defer those two
  measured captions until its action history proves which surface it is. A
  purchase control on the surprise grid or the boost sheet is still a live
  control, and any other spending or redeem control on either destination still
  aborts.
* ``balance_decreased`` — a readable coin-page balance is lower than the baseline
  recorded before the first task. Coins only go up in an authorised run, so a
  decrease proves something acted outside the policy.

An abort raises :class:`RunAborted`, which carries a named
:class:`~aliexpress_coins.runner.failures.Failure` and the screen that triggered
it. The engine reports both and still runs its return-to-coins-page path.
"""

from __future__ import annotations

import re
import statistics
import unicodedata
from collections.abc import Callable, Collection, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum

from aliexpress_coins.perception.layout import find_action_in_row, group_rows
from aliexpress_coins.perception.matching import DEFAULT_MIN_OCR_SCORE, normalize
from aliexpress_coins.perception.snapshot import Snapshot, TextBox
from aliexpress_coins.perception.state import CaptureSource, Classification, ScreenState, classify
from aliexpress_coins.runner.failures import Failure, FailureCode, failure
from aliexpress_coins.tasks.catalogue import TaskCatalogue
from aliexpress_coins.tasks.signin import read_coin_balance
from aliexpress_coins.tasks.surface import (
    Surface,
    classify_surface,
    is_boost_page,
    is_coin_page,
    is_logged_out,
    is_product_detail,
    is_surprise_grid,
    is_task_surface,
)

__all__ = [
    'DANGEROUS_WORDS',
    'UNEXPECTED_SCREEN_LIMIT',
    'AbortCode',
    'RunAborted',
    'SafetyGuard',
    'ScreenReport',
    'find_control_captions',
    'find_dangerous_controls',
    'guard_of_capture',
    'unwrap_capture',
]

_SAFETY_SOURCE_ATTRIBUTE = '_aliexpress_coins_safety_source'
_SAFETY_GUARD_ATTRIBUTE = '_aliexpress_coins_safety_guard'

UNEXPECTED_SCREEN_LIMIT = 3
"""How many identical unexpected frames in a row abort the run."""

DANGEROUS_WORDS = frozenset(
    {
        'add to bag',
        'add to cart',
        'buy',
        'buy it now',
        'buy now',
        'check out',
        'checkout',
        'order now',
        'place an order',
        'place order',
        'purchase',
        'purchase now',
        'redeem',
        'redeem now',
    }
)
"""Exact short labels that are spending/redeem *controls*, not vocabulary.

A label is dangerous only when the whole OCR line is one of these action
phrases, optionally followed by a price or count the button carries. The same
words inside a sentence are copy: the quiz page's ``Can be applied directly at
Checkout`` answer is promotional text, not a button. Bare ``cart``, ``order``
and ``orders`` are destinations or row titles, not actions, so they are
deliberately absent.
"""

_CONTROL_MAX_HEIGHT_RATIO = 5.0
"""A control caption's box is no taller than this multiple of the median text box.

The bound only rejects display-scale text. A prominent CTA can be several times
the body size on a small-print page (a 100 px caption beside 20 px text is 5x),
while a headline an order of magnitude taller is not a tappable caption. The
scale comes from the frame's own text, never a stored pixel size.
"""

_CONTROL_SUFFIX = re.compile(r'(?:[·•|:~-]\s*)?(?:\(\s*\d+\s*\)?|(?:c\$|us\s*\$|\$|cs)\s*\d[\d.,]*)')
"""A bounded price/count/separator remainder after a button caption."""

_PRODUCT_DETAIL_SAFE = frozenset({'add to cart', 'buy', 'buy now'})
_COIN_REDEEM_LABEL = 'redeem'

_LAYOUT_X_BUCKETS = 10
_LAYOUT_Y_BUCKETS = 15
"""Coarse screen-layout buckets for the unexpected-screen fingerprint."""

_COUNTDOWN = re.compile(r'^\s*\d{1,3}\s*s\s*$', re.IGNORECASE)
"""The measured ``Ns`` timer-chip form; a status-bar clock is not a countdown."""

_COUNTDOWN_RIGHT_FRACTION = 0.72
_COUNTDOWN_TOP_FRACTION = 0.12
_COUNTDOWN_BOTTOM_FRACTION = 0.88
"""The measured right-edge/content band of the browse timer chip (docs/01 §7b)."""

_SURPRISE_TASK_KEY = 'surprise_items'
"""The one executor that may legitimately sit on a headerless surprise grid."""

_SEARCH_TASK_KEY = 'search_for_what_you_love'
"""The only task that may legitimately sit on the search landing."""

_NAVIGATION_TAB_LABELS = frozenset({'home', 'shop', 'buy', 'cart', 'account'})
"""The labels on the app's fixed bottom navigation (``Home · Shop · BUY · Cart · Account``).

A literal ``BUY`` tab is chrome on every page, not a purchase control on the
task surface. The band is only excluded when these labels prove it is present.
"""

_NAVIGATION_MIN_LABELS = 3
"""How many distinct tab labels must be visible before the band is trusted."""

_NAVIGATION_MIN_CENTRE_FRACTION = 0.80
"""Tab-label centres must sit below this fraction of the frame height.

The measured home-feed row centres are at 0.936-0.947 of a 2000 px frame; the
margin accommodates a taller navigation bar at another geometry.
"""

_NAVIGATION_MAX_ROW_HEIGHT_FRACTION = 0.06
"""The tab labels must form one row, not labels scattered down the frame."""

_NAVIGATION_CLUSTER_HEIGHT_RATIO = 1.0
"""How close two tab-label baselines must be to share the navigation row.

The distance is a multiple of the frame's median candidate label height, not the
taller label's own height. A taller content label above the row ends higher and
cannot bridge itself into the bottom cluster or widen the band upward.
"""

_NAVIGATION_MAX_LABEL_HEIGHT_RATIO = 1.3
"""A tab label may be at most this multiple of the median candidate height.

The measured navigation labels are 20-28 px tall around a 25.5 px median. A
taller ``Home`` or ``Shop`` from page content is rejected before the band bounds
are computed, so it cannot stretch the band over a content-area control.
"""

_NAVIGATION_MIN_WIDTH_FRACTION = 0.5
"""The tab labels must span most of the frame's width, left tab to right tab."""

_NAVIGATION_BAND_PADDING_RATIO = 0.5
"""Vertical padding on each side of the label row, as a fraction of its height.

The measured label row is 46 px tall and the tap pill is taller than the word;
half a row height covers the icon/pill without swallowing the content above.
"""


class AbortCode(StrEnum):
    """The three structural abort conditions."""

    UNEXPECTED_SCREEN = 'unexpected_screen'
    DANGEROUS_CONTROL = 'dangerous_control'
    BALANCE_DECREASED = 'balance_decreased'


@dataclass(frozen=True, slots=True)
class ScreenReport:
    """The screen an abort saw, small enough for ``run.json`` and a log line."""

    state: str
    surface: str
    labels: tuple[str, ...]
    fingerprint: str

    @property
    def summary(self) -> str:
        """One readable sentence naming the surface and its first labels."""
        shown = ', '.join(self.labels[:4]) or 'no readable labels'
        return f'{self.state}/{self.surface}: {shown}'

    def as_dict(self) -> dict[str, object]:
        """Render the screen for the report."""
        return {
            'state': self.state,
            'surface': self.surface,
            'labels': list(self.labels),
            'fingerprint': self.fingerprint,
        }


class RunAborted(Exception):
    """A safety condition stopped the run; the engine reports it and returns home."""

    def __init__(
        self,
        *,
        code: AbortCode,
        reason: str,
        screen: ScreenReport,
        snapshot: Snapshot | None = None,
    ) -> None:
        super().__init__(reason)
        self.code = code
        self.reason = reason
        self.screen = screen
        self.snapshot = snapshot
        self.failure: Failure = failure(
            FailureCode(code.value),
            detail=f'{reason}; screen={screen.summary}',
        )

    def as_dict(self) -> dict[str, object]:
        """The abort record carried by ``run.json``."""
        return {
            'code': self.code.value,
            'reason': self.reason,
            'screen': self.screen.as_dict(),
            'failure': self.failure.as_dict(),
        }


class SafetyGuard:
    """Inspect every captured frame against the three abort conditions."""

    def __init__(
        self,
        *,
        catalogue: TaskCatalogue | None = None,
        limit: int = UNEXPECTED_SCREEN_LIMIT,
    ) -> None:
        if limit < 1:
            raise ValueError(f'limit must be positive, got {limit!r}')
        self.limit = limit
        self.catalogue = catalogue
        self._task_depth = 0
        self._task_label: str | None = None
        self._task_key: str | None = None
        self._resolve_surprise_card_controls = False
        self._pending_surprise_control: tuple[str, ScreenReport, Snapshot] | None = None
        self._streak_fingerprint: str | None = None
        self._streak = 0
        self._recovering = 0
        self._baseline_balance: float | None = None
        self._disarmed = False
        self.failure: Failure | None = None
        self.last_screen: ScreenReport | None = None
        self.last_snapshot: Snapshot | None = None
        self.frames = 0

    @property
    def task_running(self) -> bool:
        """Whether an executor is currently allowed to act."""
        return self._task_depth > 0

    @property
    def streak(self) -> int:
        """How many identical unexpected frames have been seen in a row."""
        return self._streak

    def expect_balance(self, balance: float | None) -> None:
        """Set the coin balance the run started from; ``None`` disables the check."""
        self._baseline_balance = balance

    def enable_surprise_card_resolution(self) -> None:
        """Let the surprise executor resolve safe controls on a card surface.

        A headerless card page can be the scrolled surprise grid or the app's
        lost recommendation feed. The frame alone cannot prove which, so the
        executor may defer the safe purchase captions while it tries to prove
        the surface. An unresolved deferral expires to the grid abort rather
        than silently dropping the control (#187).
        """
        self._resolve_surprise_card_controls = True
        self._pending_surprise_control = None

    def confirm_surprise_grid(self) -> None:
        """Abort on a deferred safe control once the frame is proved to be the grid."""
        pending = self._pending_surprise_control
        if pending is None:
            return
        self._pending_surprise_control = None
        reason, report, frame = pending
        self._abort(AbortCode.DANGEROUS_CONTROL, reason, report, frame)

    def disarm(self) -> None:
        """Stop inspecting after an abort so cleanup cannot abort a second time.

        The return-to-coins-page path runs after the report has already named the
        abort. Re-reading the same bad screen there would replace a clean abort
        with a cleanup failure, so the guard is deliberately disarmed first.
        """
        self._baseline_balance = None
        self._task_depth = 0
        self._task_label = None
        self._task_key = None
        self._resolve_surprise_card_controls = False
        self._pending_surprise_control = None
        self._disarmed = True
        self._recovering = 0
        self._reset_streak()

    @contextmanager
    def task(self, label: str | None = None, *, key: str | None = None) -> Iterator[None]:
        """Mark the dispatch window in which dangerous controls are fatal.

        The unexpected-screen streak starts fresh for each task: a product page
        inside a browse task is not the same surface as the task list that was
        read before it. ``key`` is the catalogue key, stable against OCR jitter
        in ``label``; it scopes screens only one executor may legitimately see.
        """
        self._task_depth += 1
        self._task_label = label
        self._task_key = key
        self._resolve_surprise_card_controls = False
        self._pending_surprise_control = None
        self._reset_streak()
        try:
            yield
        finally:
            self._task_depth -= 1
            if self._task_depth == 0:
                self._task_label = None
                self._task_key = None
                self._resolve_surprise_card_controls = False
                pending = self._pending_surprise_control
                self._pending_surprise_control = None
                self._reset_streak()
                if pending is not None:
                    # A task may not end with an unresolved spend control. Clear
                    # the bookkeeping first, then expire it as the same abort the
                    # recovery path raises (#187).
                    reason, report, frame = pending
                    self._abort(AbortCode.DANGEROUS_CONTROL, reason, report, frame)
            else:
                self._reset_streak()

    @contextmanager
    def recovering(self) -> Iterator[None]:
        """Suspend the unexpected-screen streak while the engine drives back home.

        A task that hit the limit has already failed; recovery gets the full
        bounded navigation budget before the run can be called unrecoverable.
        The balance and dangerous-control checks keep their teeth, and the
        caller turns a failed recovery into the run-level abort (#83).
        """
        self._recovering += 1
        self._reset_streak()
        try:
            yield
        finally:
            self._recovering -= 1
            if self._recovering == 0:
                self._reset_streak()

    def wrap(self, source: CaptureSource | Callable[[], Snapshot]) -> Callable[[], Snapshot]:
        """Wrap a capture seam so every frame is inspected exactly once."""

        def capture() -> Snapshot:
            snapshot = source() if callable(source) else source.capture()
            return self.inspect(snapshot)

        setattr(capture, _SAFETY_SOURCE_ATTRIBUTE, source)
        setattr(capture, _SAFETY_GUARD_ATTRIBUTE, self)
        return capture

    def inspect(self, snapshot: Snapshot) -> Snapshot:
        """Run the safety checks on one frame; return it unchanged when safe."""
        self.frames += 1
        if self._disarmed:
            return snapshot
        classification = classify(snapshot)
        surface = classify_surface(snapshot)
        report = _screen_report(snapshot, classification.state, surface)
        self.last_screen = report
        self.last_snapshot = snapshot

        if self.task_running:
            matches = _dangerous_control_matches(snapshot, self.catalogue, task_key=self._task_key)
            if matches:
                box, span = matches[0]
                label = ' '.join(span.split())
                position = _control_position(snapshot, box)
                reason = f'a {label!r} control appeared {position} while {self._task_label or "a task"} was running'
                if self._defer_surprise_control(snapshot, matches):
                    self._pending_surprise_control = (reason, report, snapshot)
                else:
                    self._abort(AbortCode.DANGEROUS_CONTROL, reason, report, snapshot)
            if not self._recovering:
                self._track_unexpected(
                    report,
                    unexpected=_is_unexpected_inside_task(
                        snapshot,
                        classification,
                        surface,
                        task_key=self._task_key,
                    ),
                )
            self._check_balance(snapshot, report)
            return snapshot

        if not self._recovering:
            self._track_unexpected(report, unexpected=_is_unexpected(snapshot, classification.state, surface))
        self._check_balance(snapshot, report)
        return snapshot

    def _defer_surprise_control(self, snapshot: Snapshot, matches: tuple[tuple[TextBox, str], ...]) -> bool:
        """Whether the surprise executor may resolve this safe card-page control.

        The frame alone cannot prove a headerless card page is the lost feed
        rather than the scrolled grid. Only the executor's action history can, so
        this defers *safe* captions on that ambiguous shape. A non-safe control
        still aborts immediately, and without an executor-enabled resolution the
        frame also aborts immediately (#187).
        """
        captions = (_control_caption(normalize(span)) for _box, span in matches)
        if (
            not self._resolve_surprise_card_controls
            or self._task_key != _SURPRISE_TASK_KEY
            or not all(caption in _PRODUCT_DETAIL_SAFE for caption in captions)
        ):
            return False
        from aliexpress_coins.tasks.surprise import _is_lost_card_surface

        return _is_lost_card_surface(snapshot)

    def _track_unexpected(self, screen: ScreenReport, *, unexpected: bool) -> None:
        """Count consecutive sightings of the same unexpected screen.

        A loading frame is not a surface: it is ignored for streak accounting.
        It must neither advance a real streak nor reset one, because the page
        that was still rendering is not evidence that the previous unknown
        screen recovered or that this one is another sighting (#202).
        """
        if screen.state == ScreenState.LOADING.value:
            return
        if not unexpected:
            self._reset_streak()
            return
        if self._streak_fingerprint == screen.fingerprint:
            self._streak += 1
        else:
            self._streak_fingerprint = screen.fingerprint
            self._streak = 1
        if self._streak >= self.limit:
            reason = f'the same unexpected screen was seen {self._streak} times in a row: {screen.summary}'
            self._abort(AbortCode.UNEXPECTED_SCREEN, reason, screen)

    def _check_balance(self, snapshot: Snapshot, screen: ScreenReport) -> None:
        baseline = self._baseline_balance
        if baseline is None or not _is_coin_page(snapshot):
            return
        current = read_coin_balance(snapshot)
        if current is None or current >= baseline:
            return
        reason = f'the coin balance decreased from {baseline:g} to {current:g}'
        self._abort(AbortCode.BALANCE_DECREASED, reason, screen)

    def _abort(
        self,
        code: AbortCode,
        reason: str,
        screen: ScreenReport,
        snapshot: Snapshot | None = None,
    ) -> None:
        frame = snapshot if snapshot is not None else self.last_snapshot
        self.failure = failure(FailureCode(code.value), detail=f'{reason}; screen={screen.summary}')
        raise RunAborted(code=code, reason=reason, screen=screen, snapshot=frame)

    def _reset_streak(self) -> None:
        self._streak_fingerprint = None
        self._streak = 0


def guard_of_capture(
    source: CaptureSource | Callable[[], Snapshot],
) -> SafetyGuard | None:
    """Return the safety guard wrapping ``source``, if the capture chain has one."""
    guard = getattr(source, _SAFETY_GUARD_ATTRIBUTE, None)
    return guard if isinstance(guard, SafetyGuard) else None


def unwrap_capture(
    source: CaptureSource | Callable[[], Snapshot],
) -> CaptureSource | Callable[[], Snapshot]:
    """Return the raw capture below any number of safety wrappers.

    The engine rebuilds the live chain as ``safety.wrap(recorder.wrap(raw))``.
    A caller may already have supplied a safety-wrapped capture, and reusing a
    context leaves the previous run's wrapper in place; stripping every marked
    layer prevents the same frame from being inspected twice.
    """
    while True:
        inner = getattr(source, _SAFETY_SOURCE_ATTRIBUTE, None)
        if inner is None:
            return source
        source = inner


def find_control_captions(snapshot: Snapshot) -> tuple[TextBox, ...]:
    """Return every caption-sized dangerous line, before any policy exemption.

    This is the label-and-geometry half of the guard: no page, row or task
    exemption is applied. The guard consumes the paired captions internally so
    it can drop exempt controls, and the surprise executor consumes these boxes
    to tell a caption painted inside a product photograph from page chrome
    (#139). The app's fixed bottom-navigation band is excluded by place, so a
    nav ``BUY`` tab is not returned; a box here is still not by itself evidence
    that the run must abort.
    """
    return tuple(box for box, _caption, _span in _control_captions(snapshot, skip_ids=frozenset()))


def find_dangerous_controls(
    snapshot: Snapshot,
    catalogue: TaskCatalogue | None = None,
    *,
    task_key: str | None = None,
) -> tuple[TextBox, ...]:
    """Return the OCR boxes that name a live buy/checkout/cart/redeem caption.

    A control is one OCR line whose box is caption-sized relative to the
    frame's median text height and whose whole normalised text is an action
    caption, optionally followed by a bounded price/count/separator. A wrapped
    two-line caption is recovered from its row. The app's fixed bottom
    navigation (``Home · Shop · BUY · Cart · Account``) is chrome, not a task
    surface: when its tab labels prove the band is present, controls inside that
    band are excluded by place. A purchase control in the content area above it
    is still live. The known surprise-item product detail page is exempt for its
    two purchase buttons because the task visits that page deliberately and
    never taps them. A headerless card page is ambiguous between the scrolled
    surprise grid and the app's lost feed; the guard reports the safe captions
    there, and the surprise executor may have the guard defer them until its
    action history proves which surface it is. Any other dangerous control on
    that surface still aborts. With a catalogue, the labels of *denied* task rows
    are exempt (policy refuses those rows); a purchase label beside an allowed
    row is still a live control.

    On the surprise grid the caption can be text painted inside a merchant's
    product photograph, which is not a control the run can press (#139). Those
    captions are exempt only for the surprise task and only when the tile
    resolver places them inside a card's image band; a caption in page chrome,
    a card action area, or any other task remains live.
    """
    return tuple(box for box, _span in _dangerous_control_matches(snapshot, catalogue, task_key=task_key))


def _dangerous_control_matches(
    snapshot: Snapshot,
    catalogue: TaskCatalogue | None = None,
    *,
    task_key: str | None = None,
) -> tuple[tuple[TextBox, str], ...]:
    """Live controls with the exact text span that produced each match."""
    product_detail = _is_product_detail(snapshot)
    skip_ids = _refused_row_labels(snapshot, catalogue)
    skip_ids.update(_product_imagery_caption_ids(snapshot, task_key))
    found: list[tuple[TextBox, str]] = []
    for box, _caption, span in _control_captions(
        snapshot,
        skip_ids=skip_ids,
        exempt=lambda caption: _is_exempt_caption(snapshot, caption, product_detail=product_detail),
    ):
        found.append((box, span))
    return tuple(found)


def _control_captions(
    snapshot: Snapshot,
    *,
    skip_ids: Collection[int],
    exempt: Callable[[str], bool] | None = None,
) -> tuple[tuple[TextBox, str, str], ...]:
    """Detect caption-sized action labels, honouring the caller's skips.

    Each result carries the OCR box, the normalised caption and the span that
    spelled it, so an abort can quote what actually matched. ``exempt`` is
    applied before a detection enters the result, so an exempt control is not
    allowed to shadow another caption in the same row. The surprise executor
    passes no predicate: it wants every painted caption so it can map it to a
    product card (#139).

    The fixed bottom-navigation band is skipped before any match is considered.
    Its presence is derived from the tab labels themselves, so a frame without
    those labels keeps every caption live; this scopes the scan by place rather
    than dropping a ``BUY`` spelling everywhere.
    """
    median_height = _median_text_height(snapshot)
    band = _navigation_band(snapshot)
    skipped_ids = set(skip_ids)
    if band is not None:
        skipped_ids.update(id(box) for box in snapshot.boxes if _inside_navigation_band(box, band))
    found: list[tuple[TextBox, str, str]] = []
    found_ids: set[int] = set()
    for box in snapshot.boxes:
        if id(box) in skipped_ids or box.score < DEFAULT_MIN_OCR_SCORE:
            continue
        text = normalize(box.text)
        if not text:
            continue
        caption = _control_caption(text)
        if caption is None or not _is_control_box(box, median_height):
            continue
        if exempt is not None and exempt(caption):
            continue
        found.append((box, caption, box.text.strip()))
        found_ids.add(id(box))

    # A button whose caption wraps over two OCR lines is still one control;
    # its row carries the complete caption. Rows already matched above are
    # skipped so a sidecar price is not reported as a second control.
    for row in group_rows(snapshot.boxes, snapshot.geometry):
        if any(id(box) in found_ids for box in row.boxes):
            continue
        visible = [box for box in row.boxes if id(box) not in skipped_ids]
        candidate = next(
            (box for box in visible if box.score >= DEFAULT_MIN_OCR_SCORE and normalize(box.text)),
            None,
        )
        if candidate is None or not _is_control_box(candidate, median_height):
            continue
        # Only the boxes the caller did not skip may spell the row caption.
        # Otherwise a photo caption's sidecar price, the unskipped half of a
        # wrapped caption, or a nav tab would be attributed to a different box
        # and abort on the very text this exemption is meant to ignore (#139,
        # #217).
        span = ' '.join(box.text.strip() for box in visible).strip()
        caption = _control_caption(normalize(span))
        if caption is None or (exempt is not None and exempt(caption)):
            continue
        found.append((candidate, caption, span))

    return tuple(found)


def _navigation_band(snapshot: Snapshot) -> tuple[float, float] | None:
    """The app's fixed bottom-navigation band, or ``None`` when it is absent.

    The band is derived from the frame, never from a stored pixel row: the
    nav-like labels are clustered by baseline using the median candidate label
    height, after rejecting labels much taller than that median; the bottom-most
    cluster with at least three distinct tab labels spread across most of the
    frame width is the navigation row. Its top and bottom are that row extended
    by half its height. A frame that merely contains the word ``BUY`` somewhere,
    or a single ``Home`` label, has no band and keeps its purchase controls live;
    a stray ``Home`` in the content above the real row neither disables the band
    nor widens it.
    """
    height = snapshot.height
    if height <= 0:
        return None
    candidates = [
        box
        for box in snapshot.boxes
        if box.score >= DEFAULT_MIN_OCR_SCORE
        and normalize(box.text) in _NAVIGATION_TAB_LABELS
        and box.center[1] >= height * _NAVIGATION_MIN_CENTRE_FRACTION
    ]
    if not candidates:
        return None
    typical_height = statistics.median(box.height for box in candidates)
    candidates = [box for box in candidates if box.height <= typical_height * _NAVIGATION_MAX_LABEL_HEIGHT_RATIO]
    typical_height = statistics.median(box.height for box in candidates)
    ordered = sorted(candidates, key=lambda box: box.bbox[3])
    clusters: list[list[TextBox]] = []
    for box in ordered:
        if clusters:
            previous = clusters[-1][-1]
            if box.bbox[3] - previous.bbox[3] <= typical_height * _NAVIGATION_CLUSTER_HEIGHT_RATIO:
                clusters[-1].append(box)
                continue
        clusters.append([box])

    for cluster in reversed(clusters):
        if len({normalize(box.text) for box in cluster}) < _NAVIGATION_MIN_LABELS:
            continue
        top = min(box.bbox[1] for box in cluster)
        bottom = max(box.bbox[3] for box in cluster)
        if bottom - top > height * _NAVIGATION_MAX_ROW_HEIGHT_FRACTION:
            continue
        left = min(box.bbox[0] for box in cluster)
        right = max(box.bbox[2] for box in cluster)
        if right - left < snapshot.width * _NAVIGATION_MIN_WIDTH_FRACTION:
            continue
        margin = (bottom - top) * _NAVIGATION_BAND_PADDING_RATIO
        return max(0.0, top - margin), min(float(height), bottom + margin)
    return None


def _inside_navigation_band(box: TextBox, band: tuple[float, float]) -> bool:
    """Whether ``box`` sits in the derived bottom-navigation band."""
    return band[0] <= box.center[1] <= band[1]


def _control_position(snapshot: Snapshot, box: TextBox) -> str:
    """Name a matched control's vertical place, including the navigation band.

    The abort record must be verifiable without pulling frames: the operator
    sees the matched span (the caller quotes it) and this y-position, and can
    tell a chrome false positive from a content control.
    """
    _, y = box.center
    fraction = y / max(1, snapshot.height)
    band = _navigation_band(snapshot)
    if band is None:
        return f'at y={y:.0f} ({fraction:.2f} of frame), with no navigation band detected'
    top, bottom = band
    where = 'inside' if _inside_navigation_band(box, band) else 'outside'
    return f'at y={y:.0f} ({fraction:.2f} of frame), {where} the navigation band (y {top:.0f}-{bottom:.0f})'


def _product_imagery_caption_ids(snapshot: Snapshot, task_key: str | None) -> set[int]:
    """The captions painted inside product photographs on the surprise grid.

    Only the surprise executor visits this page, and only its tile resolver can
    say which part of the frame is a card's image. The import is lazy so the
    safety module stays below the task layer at import time, the same pattern
    the unexpected-screen branch uses for the scrolled grid (#100, #139).
    """
    if task_key != _SURPRISE_TASK_KEY:
        return set()
    from aliexpress_coins.tasks.surprise import _is_scrolled_grid, find_imagery_captions, is_surprise_grid

    if not is_surprise_grid(snapshot) and not _is_scrolled_grid(snapshot):
        return set()
    return {id(box) for box, _tile in find_imagery_captions(snapshot)}


def _control_caption(text: str) -> str | None:
    """The action caption matched by the whole normalised line, if any.

    The caption must match a :data:`DANGEROUS_WORDS` entry from the start; the
    only permitted remainder is a price, a count, or their separator. A sentence
    that merely contains ``checkout`` or ``redeem`` stays copy and cannot abort.
    """
    for caption in DANGEROUS_WORDS:
        if text == caption:
            return caption
        if text.startswith(f'{caption} '):
            remainder = text[len(caption) + 1 :].strip()
            if remainder and _CONTROL_SUFFIX.fullmatch(remainder):
                return caption
    return None


def _is_exempt_caption(snapshot: Snapshot, caption: str, *, product_detail: bool) -> bool:
    """Apply the coin-page redeem and known product-detail exemptions."""
    if caption == _COIN_REDEEM_LABEL and _is_coin_page(snapshot):
        return True
    return product_detail and caption in _PRODUCT_DETAIL_SAFE


def _median_text_height(snapshot: Snapshot) -> float | None:
    """The median height of readable text boxes, the frame's caption scale."""
    heights = [
        box.height
        for box in snapshot.boxes
        if box.height > 0 and box.text.strip() and box.score >= DEFAULT_MIN_OCR_SCORE
    ]
    return float(statistics.median(heights)) if heights else None


def _is_control_box(box: TextBox, median_height: float | None) -> bool:
    """Whether ``box`` is one caption-sized line, not a display headline."""
    if median_height is None or median_height <= 0 or box.height <= 0:
        return False
    return box.height <= median_height * _CONTROL_MAX_HEIGHT_RATIO


def _screen_report(snapshot: Snapshot, state: ScreenState, surface: Surface) -> ScreenReport:
    boxes = tuple(box for box in snapshot.boxes if box.text.strip() and box.score >= DEFAULT_MIN_OCR_SCORE)
    labels = tuple(box.text.strip() for box in boxes)
    ordered = sorted(boxes, key=lambda box: (box.bbox[1], box.bbox[0]))
    # A stuck screen repeats its layout even when OCR misreads a character.
    # Quantised centres plus the initials of the first few labels identify it
    # without depending on every glyph, so jitter does not reset the streak.
    layout = tuple(
        (
            round(box.center[0] / max(1, snapshot.width) * _LAYOUT_X_BUCKETS),
            round(box.center[1] / max(1, snapshot.height) * _LAYOUT_Y_BUCKETS),
        )
        for box in ordered[:8]
    )
    markers = tuple((normalize(box.text)[:3] or '?') for box in ordered[:3])
    fingerprint = f'{state.value}/{surface.value}/{layout}/{markers}'
    return ScreenReport(
        state=state.value,
        surface=surface.value,
        labels=labels,
        fingerprint=fingerprint,
    )


def _is_unexpected(snapshot: Snapshot, state: ScreenState, surface: Surface) -> bool:
    if is_logged_out(snapshot):
        return False
    if surface is Surface.NON_APP:
        # The route policy owns recovery from a measured launcher/clock frame.
        # Counting it as an unexplained screen would abort before that route runs.
        return False
    if surface is Surface.EVENT_PAGE:
        # A known invite-only event destination is not an unknown screen (#198).
        return False
    if state in (ScreenState.UNKNOWN, ScreenState.ERROR):
        return True
    return state is ScreenState.PAGE and surface is Surface.UNKNOWN


def _is_unexpected_inside_task(
    snapshot: Snapshot,
    classification: Classification,
    surface: Surface,
    *,
    task_key: str | None,
) -> bool:
    """A task page only counts as unexpected when its content is truly unknown.

    Known task pages classify as ``PAGE``; a measured surprise product detail and
    a signed-out screen are known too. Transient states are not "stuck": a blank
    WebView is loading evidence, the empty boost page is a documented reset, and
    a running countdown is an allowed browse destination. Those are left to the
    executor's own settle timeout. Anything else that stays unknown or dead for
    three captures is a stuck screen.
    """
    if _is_product_detail(snapshot) or is_logged_out(snapshot):
        return False
    if surface is Surface.NON_APP:
        return False
    if surface is Surface.EMPTY_BOOST:
        return False
    if surface is Surface.EVENT_PAGE:
        # An invite-only event landing is a known destination reached by the
        # task's own tap, not an unexplained screen (#198).
        return False
    if task_key == _SEARCH_TASK_KEY and surface in (Surface.SEARCH_LANDING, Surface.SEARCH_RESULTS):
        return False
    if task_key == _SURPRISE_TASK_KEY:
        # Only the surprise executor navigates to a headerless scrolled grid.
        # The predicate lives with that executor so the two cannot drift; every
        # other task on the same frame still counts as unexpected.
        from aliexpress_coins.tasks.surprise import _is_scrolled_grid

        if _is_scrolled_grid(snapshot):
            return False
    if any(evidence.signal == 'blank_frame' for evidence in classification.evidence):
        return False
    if _has_countdown(snapshot):
        return False
    return classification.state in (ScreenState.UNKNOWN, ScreenState.ERROR)


def _has_countdown(snapshot: Snapshot) -> bool:
    left = snapshot.width * _COUNTDOWN_RIGHT_FRACTION
    top = snapshot.height * _COUNTDOWN_TOP_FRACTION
    bottom = snapshot.height * _COUNTDOWN_BOTTOM_FRACTION
    for box in snapshot.boxes:
        if box.score < DEFAULT_MIN_OCR_SCORE:
            continue
        centre_x, centre_y = box.center
        if centre_x < left or not top <= centre_y <= bottom:
            continue
        if _COUNTDOWN.match(unicodedata.normalize('NFKC', box.text)):
            return True
    return False


def _refused_row_labels(snapshot: Snapshot, catalogue: TaskCatalogue | None) -> set[int]:
    """Labels of catalogue-denied task rows with an action, not live controls.

    The boost list always renders the refused families, including ``Place an
    order on this page`` and ``Add 5 items to your cart``, each with its own
    ``GO``. Those are policy decisions, not controls the running task can press:
    the dispatcher never hands them to an executor. Only a label the catalogue
    actually denies is exempt; a dangerous label beside an allowed row's ``GO``
    remains a live control.
    """
    if catalogue is None:
        return set()
    protected: set[int] = set()
    for row in group_rows(snapshot.boxes, snapshot.geometry):
        action = find_action_in_row(row)
        if action is None:
            continue
        title = next(
            (box for box in row.boxes if box is not action and any(character.isalpha() for character in box.text)),
            None,
        )
        if title is None:
            continue
        decision = catalogue.decide(title.text)
        if decision.denied and decision.rule is not None:
            protected.update(id(box) for box in row.boxes if box is not action)
    return protected


def _is_product_detail(snapshot: Snapshot) -> bool:
    """Whether the frame is a known product page, not a task list or grid.

    The shared matcher accepts either the ``Item N/n`` counter or the pair of
    purchase captions. The 2026-11-30 failure frame carried both captions in its
    sticky action bar but no item counter, so the old counter-only test let the
    guard abort on a legitimate destination (issue #187). A task surface keeps
    precedence: a sheet or grid that happens to carry both captions is still a
    task surface and its live control still aborts.
    """
    return (
        is_product_detail(snapshot)
        and not is_task_surface(snapshot)
        and not is_surprise_grid(snapshot)
        and not is_boost_page(snapshot)
    )


def _is_coin_page(snapshot: Snapshot) -> bool:
    return is_coin_page(snapshot)
