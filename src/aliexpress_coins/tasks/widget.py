"""Execute the measured ``Add & start using our widget`` task (#204).

Measured on the reference device on 2026-12-03:

* the row's ``GO`` opens an in-app sheet headed ``Get extra +5 daily`` with
  ``By checking in with coins widget`` and a single ``Add widget & get 1``
  control — not a deep link and not the widget picker directly;
* that control opens Launcher3's ``AddItemActivity`` pin dialog
  (``Add to home screen`` / ``Cancel``), which binds
  ``AECoin2x2NormalWidget`` to ``com.android.launcher3`` when accepted;
* the row is credited only after the placed widget is used (a tap on the
  widget's ``Check in now`` hotspot opens the app), and the sheet then shows a
  completed check control for the row; the balance moved 260 -> 261;
* removing the widget from the home screen did not withdraw the credit, so the
  executor always removes the item it created before it returns.

The executor is deliberately strict about evidence: the widget must be present
in ``dumpsys appwidget`` before it is used, the launched app must be foreground,
and a readable balance increase is the claim. A widget that was placed but never
used is not a completion (#27's open question, answered here).
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum

from aliexpress_coins.control.controller import Controller, DragRecord, TapRecord
from aliexpress_coins.control.popups import PopupCorpus
from aliexpress_coins.perception.matching import DEFAULT_MIN_OCR_SCORE, find_text, normalize
from aliexpress_coins.perception.scroll import ScrollResult
from aliexpress_coins.perception.snapshot import Snapshot, TextBox
from aliexpress_coins.perception.state import CaptureSource, ScreenState, classify
from aliexpress_coins.perception.templates import TemplateStore
from aliexpress_coins.runner.errors import RunInterrupted
from aliexpress_coins.runner.safety import RunAborted
from aliexpress_coins.runner.state import DailyStateStore
from aliexpress_coins.tasks.catalogue import AllowedTaskSpec, TaskCategory
from aliexpress_coins.tasks.discovery import RosterEntry
from aliexpress_coins.tasks.dispatch import authorization_of
from aliexpress_coins.tasks.errors import TaskError
from aliexpress_coins.tasks.shortcut import (
    DEFAULT_BALANCE_GRACE,
    DEFAULT_INTERVAL,
    DEFAULT_MODAL_TIMEOUT,
    _absence_confirmed,
    _bright_increase,
    _capture,
    _read_balance_and_row,
    _read_row,
    _remember_labels,
    _return_to_coin_page,
    _settled_action,
    _trusted_balance,
    _wait_for_balance,
)
from aliexpress_coins.tasks.surface import (
    RouteFirer,
    Surface,
    SurfaceRoute,
    classify_surface,
    contains_text,
    is_boost_page,
)

__all__ = [
    'DEFAULT_WIDGET_TIMEOUT',
    'WIDGET_ADD_LABEL',
    'WIDGET_HOME_MARKERS',
    'WIDGET_MODAL_MARKERS',
    'WIDGET_REMOVE_TARGET',
    'WidgetOutcome',
    'WidgetResult',
    'run_widget_task',
]

DEFAULT_WIDGET_TIMEOUT = 10.0
"""How long the widget sheet, launcher pin dialog or home pager may take."""

WIDGET_MODAL_MARKERS: tuple[str, ...] = (
    'Get extra +5',
    'By checking in with coins widget',
    'Add widget & get',
)
"""The measured in-app sheet opened by the row's ``GO``."""

WIDGET_ADD_LABEL = 'Add widget & get'
"""The sheet's explicit add control; OCR may append the reward digit."""

ADD_TO_HOME_LABEL = 'Add to home screen'
"""Launcher3's explicit pin confirmation."""

WIDGET_HOME_MARKERS: tuple[str, ...] = (
    'Check in now',
    'Coins widget',
    'Daily Coins',
)
"""Labels that prove the viewed home page carries the AliExpress coins widget."""

WIDGET_REMOVE_TARGET = (0.518, 0.130)
"""The launcher's measured ``Remove`` drop target, as a frame fraction.

Captured during a long-press drag on the 1200x2000 reference frame: the OCR box
was ``(563,245)-(680,276)``, centre ``(621,260)``. It is a fraction, not a
stored pixel, so it follows the frame geometry. The target only exists while a
widget is being dragged, which is why the executor drags in one gesture.
"""

WIDGET_DRAG_MS = 3000
"""A long enough hold for Launcher3 to start a widget drag, not a flick."""

MAX_HOME_PAGES = 3
"""How many home-screen pages may be inspected for the placed widget."""

MANUAL_WIDGET_CLEANUP = 'long-press the AliExpress Coins widget and drag it to Remove'
"""The operator-facing fallback when the launcher drag cannot be driven."""


class WidgetOutcome(StrEnum):
    """What one widget-row attempt established."""

    COMPLETED = 'completed'
    FAILED = 'failed'
    SKIPPED = 'skipped'


@dataclass(frozen=True, slots=True)
class WidgetResult:
    """The evidence behind one widget-row attempt."""

    key: str
    title: str
    outcome: WidgetOutcome
    verification: str
    detail: str
    limit: int
    done_today_before: int
    done_today_after: int
    balance_before: float | None = None
    balance_after: float | None = None
    modal_labels: tuple[str, ...] = ()
    taps: tuple[TapRecord, ...] = ()
    drags: tuple[DragRecord, ...] = ()
    recorded: bool = False
    widget_created: bool = False
    widget_bound: bool = False
    widget_launched: bool = False
    widget_removed: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, 'modal_labels', tuple(self.modal_labels))
        object.__setattr__(self, 'taps', tuple(self.taps))
        object.__setattr__(self, 'drags', tuple(self.drags))

    @property
    def completed(self) -> bool:
        """Whether the row was credited and state was recorded."""
        return self.outcome is WidgetOutcome.COMPLETED

    def as_dict(self) -> dict[str, object]:
        """Render the attempt for ``run.json``."""
        return {
            'key': self.key,
            'title': self.title,
            'outcome': self.outcome.value,
            'verification': self.verification,
            'detail': self.detail,
            'limit': self.limit,
            'done_today_before': self.done_today_before,
            'done_today_after': self.done_today_after,
            'balance_before': self.balance_before,
            'balance_after': self.balance_after,
            'modal_labels': list(self.modal_labels),
            'taps': [tap.as_dict() for tap in self.taps],
            'drags': [drag.as_dict() for drag in self.drags],
            'recorded': self.recorded,
            'widget_created': self.widget_created,
            'widget_bound': self.widget_bound,
            'widget_launched': self.widget_launched,
            'widget_removed': self.widget_removed,
        }


@dataclass(slots=True)
class _Attempt:
    """Mutable evidence collected while one widget row is driven."""

    labels: list[str]
    taps: list[TapRecord]
    drags: list[DragRecord]
    created: bool = False
    bound: bool = False
    launched: bool = False
    removed: bool = False


def run_widget_task(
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
    modal_timeout: float = DEFAULT_MODAL_TIMEOUT,
    interval: float = DEFAULT_INTERVAL,
    settle: float = 0.0,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    logger: logging.Logger | None = None,
    widget_present: Callable[[], bool | None] | None = None,
    app_foreground: Callable[[], bool | None] | None = None,
) -> WidgetResult:
    """Add, use, verify and remove the measured 2x2 coins widget.

    ``corpus``, ``templates``, ``route`` and ``settle`` are accepted for the
    engine's common executor signature. ``widget_present`` is the live
    ``dumpsys appwidget`` probe; without it the binding cannot be proved and a
    placement is reported ``widget_unverified`` rather than assumed. The widget
    is removed before the result is returned, whether or not the row credited,
    because a run must leave the home screen as it found it.
    """
    log = logger if logger is not None else logging.getLogger(__name__)
    spec = _allowed_spec(entry)
    limit = spec.max_per_run
    done_before = state.count(spec.key)
    if done_before >= limit:
        result = _result(
            spec,
            entry.title,
            WidgetOutcome.SKIPPED,
            verification='daily_limit',
            detail=f'{spec.key!r} already completed {done_before} time(s) today; the limit is {limit}',
            done_before=done_before,
        )
        _log_result(log, result)
        return result
    if modal_timeout <= 0:
        raise ValueError(f'modal_timeout must be positive, got {modal_timeout!r}')
    if interval <= 0:
        raise ValueError(f'interval must be positive, got {interval!r}')
    if settle < 0:
        raise ValueError(f'settle must not be negative, got {settle!r}')

    initial = snapshot if snapshot is not None else _capture(capture)
    balance_before = _trusted_balance(initial)
    attempt = _Attempt(labels=[], taps=[], drags=[])
    found = _read_row(
        controller,
        capture,
        entry.title,
        initial,
        subtitle_patterns=entry.spec.label_patterns if entry.spec is not None else (),
        clock=clock,
        sleep=sleep,
        settle=settle,
        interval=interval,
    )
    if found.target is None and not _absence_confirmed(found):
        found = _read_row(
            controller,
            capture,
            entry.title,
            _capture(capture),
            subtitle_patterns=entry.spec.label_patterns if entry.spec is not None else (),
            clock=clock,
            sleep=sleep,
            settle=settle,
            interval=interval,
        )
    action = found.target
    if action is None:
        if _absence_confirmed(found):
            result = _result(
                spec,
                entry.title,
                WidgetOutcome.SKIPPED,
                verification='row_vanished',
                detail=(f'{entry.title!r} is not on the scrolled boost list; no widget control was tapped'),
                done_before=done_before,
                balance_before=balance_before,
                attempt=attempt,
            )
        else:
            result = _surface_failure(
                spec,
                entry.title,
                found,
                done_before=done_before,
                balance_before=balance_before,
                stage='the first boost read',
                attempt=attempt,
            )
        _log_result(log, result)
        return result

    if balance_before is None:
        balance_before, found, _, pre_read = _read_balance_and_row(
            controller,
            capture,
            corpus,
            navigate,
            route,
            entry.title,
            subtitle_patterns=entry.spec.label_patterns if entry.spec is not None else (),
            before_route=found.last,
            templates=templates,
            modal_timeout=modal_timeout,
            interval=interval,
            settle=settle,
            clock=clock,
            sleep=sleep,
            log=log,
        )
        action = found.target
        if balance_before is None:
            result = _result(
                spec,
                entry.title,
                WidgetOutcome.FAILED,
                verification='balance_unreadable_before',
                detail=(
                    'the coin balance could not be read from a trusted coin page before the dispatch '
                    f'(surface={classify_surface(pre_read.snapshot).value}); no widget-row GO tap was issued'
                ),
                done_before=done_before,
                attempt=attempt,
            )
            _log_result(log, result)
            return result
        if action is None:
            result = _surface_failure(
                spec,
                entry.title,
                found,
                done_before=done_before,
                balance_before=balance_before,
                stage='the trusted balance pre-read',
                note='the row was not re-resolved after re-opening the boost list',
                attempt=attempt,
            )
            _log_result(log, result)
            return result

    action, found = _settled_action(
        controller,
        capture,
        entry.title,
        found,
        subtitle_patterns=entry.spec.label_patterns if entry.spec is not None else (),
        settle=settle,
        interval=interval,
        clock=clock,
        sleep=sleep,
    )
    if action is None:
        result = _result(
            spec,
            entry.title,
            WidgetOutcome.FAILED,
            verification='row_not_settled',
            detail=(
                f'{entry.title!r} could not be re-read on a settled frame before the tap '
                f'(surface={classify_surface(found.last).value}); no widget-row GO tap was issued'
            ),
            done_before=done_before,
            balance_before=balance_before,
            attempt=attempt,
        )
        _log_result(log, result)
        return result

    preexisting = _read_widget_presence(widget_present, log)
    attempt.taps.append(
        controller.tap_box(action, why='open the widget task sheet and read its Add control', label=entry.title),
    )
    modal = _wait_for_widget_modal(capture, timeout=modal_timeout, interval=interval, clock=clock, sleep=sleep)
    if modal is not None:
        _remember_labels(attempt.labels, modal)
        add = _find_add_control(modal)
        if add is None:
            result = _widget_failure(
                spec,
                entry.title,
                'widget_sheet_no_add',
                'the widget sheet was shown but its explicit Add control was not read; no control was guessed at',
                done_before=done_before,
                balance_before=balance_before,
                attempt=attempt,
            )
            _log_result(log, result)
            return result

        attempt.taps.append(
            controller.tap_box(add, why='ask the app to place its 2x2 coins widget', label=WIDGET_ADD_LABEL),
        )
        attempt.created = preexisting is not True
        pin = _wait_for_label(
            capture,
            ADD_TO_HOME_LABEL,
            timeout=max(modal_timeout, DEFAULT_WIDGET_TIMEOUT),
            interval=interval,
            clock=clock,
            sleep=sleep,
            labels=attempt.labels,
        )
        if pin is None:
            result = _widget_failure(
                spec,
                entry.title,
                'widget_pin_sheet_absent',
                "the widget Add control was tapped but Launcher3's 'Add to home screen' pin dialog did not appear",
                done_before=done_before,
                balance_before=balance_before,
                attempt=attempt,
            )
            _log_result(log, result)
            return result
        confirm = find_text(pin, ADD_TO_HOME_LABEL)
        if confirm is None:  # pragma: no cover - _wait_for_label found it in this frame
            result = _widget_failure(
                spec,
                entry.title,
                'widget_pin_sheet_absent',
                "the pin dialog appeared but its 'Add to home screen' control could not be read",
                done_before=done_before,
                balance_before=balance_before,
                attempt=attempt,
            )
            _log_result(log, result)
            return result
        attempt.taps.append(
            controller.tap_box(
                confirm.box,
                why='accept the launcher pin dialog and place the coins widget',
                label=ADD_TO_HOME_LABEL,
            ),
        )
        bound = _wait_for_widget_bound(
            widget_present,
            timeout=max(modal_timeout, DEFAULT_WIDGET_TIMEOUT),
            interval=interval,
            clock=clock,
            sleep=sleep,
            log=log,
        )
        attempt.bound = bound is True
        if bound is not True:
            result = _widget_failure(
                spec,
                entry.title,
                'widget_unverified' if bound is None else 'widget_not_bound',
                (
                    'the pin dialog was accepted but the launcher binding could not be read; '
                    'the placed widget was not treated as evidence'
                    if bound is None
                    else 'the pin dialog was accepted but dumpsys appwidget never bound '
                    'AECoin2x2NormalWidget to com.android.launcher3'
                ),
                done_before=done_before,
                balance_before=balance_before,
                attempt=attempt,
            )
            _log_result(log, result)
            return result

        _close_app_sheet(controller, capture, attempt)
        attempt.launched = _launch_from_widget(
            controller,
            capture,
            timeout=max(modal_timeout, DEFAULT_WIDGET_TIMEOUT),
            interval=interval,
            clock=clock,
            sleep=sleep,
            app_foreground=app_foreground,
            labels=attempt.labels,
            taps=attempt.taps,
            log=log,
        )
        if not attempt.launched:
            result = _widget_failure(
                spec,
                entry.title,
                'widget_launch_failed',
                'the widget is bound, but tapping its home-screen control did not open the app',
                done_before=done_before,
                balance_before=balance_before,
                attempt=attempt,
                cleanup=_remove_created_widget(
                    controller,
                    capture,
                    widget_present=widget_present,
                    interval=interval,
                    clock=clock,
                    sleep=sleep,
                    log=log,
                    drags=attempt.drags,
                ),
            )
            _log_result(log, result)
            return result

        arrival = _return_to_coin_page(
            capture,
            navigate,
            route,
            timeout=max(modal_timeout, DEFAULT_WIDGET_TIMEOUT),
            interval=interval,
            clock=clock,
            sleep=sleep,
            log=log,
        )
        final, balance_after = _wait_for_balance(
            capture,
            balance_before,
            timeout=DEFAULT_BALANCE_GRACE,
            interval=interval,
            clock=clock,
            sleep=sleep,
        )
        if not _bright_increase(balance_before, balance_after) and not arrival.settled:
            final = _return_to_coin_page(
                capture,
                navigate,
                route,
                timeout=max(modal_timeout, DEFAULT_WIDGET_TIMEOUT),
                interval=interval,
                clock=clock,
                sleep=sleep,
                log=log,
            )
            balance_after = _trusted_balance(final.snapshot)

        attempt.removed = _remove_created_widget(
            controller,
            capture,
            widget_present=widget_present,
            interval=interval,
            clock=clock,
            sleep=sleep,
            log=log,
            drags=attempt.drags,
        )
        if _bright_increase(balance_before, balance_after):
            done_after = state.record(spec.key, balance=balance_after)
            detail = (
                f'the widget was bound, launched and removed; balance moved {balance_before:g} -> {balance_after:g}'
                if attempt.removed
                else (
                    f'the widget was bound, launched and the balance moved {balance_before:g} -> {balance_after:g}; '
                    f'the widget removal could not be verified — remove it manually: {MANUAL_WIDGET_CLEANUP}'
                )
            )
            result = _result(
                spec,
                entry.title,
                WidgetOutcome.COMPLETED,
                verification='balance_delta',
                detail=detail,
                done_before=done_before,
                done_after=done_after,
                balance_before=balance_before,
                balance_after=balance_after,
                attempt=attempt,
                recorded=True,
            )
            _log_result(log, result)
            return result

        result = _widget_failure(
            spec,
            entry.title,
            'balance_unreadable_after' if balance_after is None else 'widget_no_credit',
            (
                'the widget was bound and launched, but no trusted balance could be read afterwards '
                f'(surface={classify_surface(final.snapshot).value}, settled={final.settled})'
                if balance_after is None
                else (
                    'the widget was bound and launched, but the balance did not move by the advertised +1 '
                    f'({balance_before!r} -> {balance_after!r})'
                )
            ),
            done_before=done_before,
            balance_before=balance_before,
            balance_after=balance_after,
            attempt=attempt,
            cleanup=_remove_created_widget(
                controller,
                capture,
                widget_present=widget_present,
                interval=interval,
                clock=clock,
                sleep=sleep,
                log=log,
            ),
        )
        _log_result(log, result)
        return result

    # No widget sheet appeared. Keep the direct-credit path for a build that
    # pays the row without exposing the measured sheet; a +1 is still the only
    # completion evidence, and the failure names the missing sheet otherwise.
    arrival = _return_to_coin_page(
        capture,
        navigate,
        route,
        timeout=max(modal_timeout, DEFAULT_WIDGET_TIMEOUT),
        interval=interval,
        clock=clock,
        sleep=sleep,
        log=log,
    )
    balance_after = _trusted_balance(arrival.snapshot)
    if _bright_increase(balance_before, balance_after):
        done_after = state.record(spec.key, balance=balance_after)
        result = _result(
            spec,
            entry.title,
            WidgetOutcome.COMPLETED,
            verification='balance_delta',
            detail=f"balance moved {balance_before:g} -> {balance_after:g} after the widget row's GO",
            done_before=done_before,
            done_after=done_after,
            balance_before=balance_before,
            balance_after=balance_after,
            attempt=attempt,
            recorded=True,
        )
        _log_result(log, result)
        return result
    result = _result(
        spec,
        entry.title,
        WidgetOutcome.FAILED,
        verification='widget_sheet_absent' if balance_after is not None else 'balance_unreadable_after',
        detail=(
            f'{entry.title!r} was tapped but the measured widget sheet did not appear '
            f'(balance {balance_before!r} -> {balance_after!r})'
        ),
        done_before=done_before,
        balance_before=balance_before,
        balance_after=balance_after,
        attempt=attempt,
    )
    _log_result(log, result)
    return result


def _allowed_spec(entry: RosterEntry) -> AllowedTaskSpec:
    spec = entry.spec
    if not entry.allowed or spec is None or entry.dispatch_target is None:
        reason = entry.reason or 'no allowed action is exposed'
        raise TaskError(f'{entry.title!r} is not dispatchable: {reason}')
    if spec.category is not TaskCategory.WIDGET:
        raise TaskError(f'{entry.title!r} is {spec.category.value!r}, not a widget task')
    authorization_of(entry)
    return spec


def _wait_for_widget_modal(
    capture: CaptureSource,
    *,
    timeout: float,
    interval: float,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
) -> Snapshot | None:
    """Poll for the in-app widget sheet without accepting another modal."""
    deadline = clock() + timeout
    while True:
        frame = _capture(capture)
        if any(contains_text(frame, marker) for marker in WIDGET_MODAL_MARKERS):
            return frame
        if clock() >= deadline:
            return None
        sleep(min(interval, max(0.0, deadline - clock())))


def _find_add_control(frame: Snapshot) -> TextBox | None:
    """Find the sheet's Add control, tolerating an OCR-appended reward digit."""
    match = find_text(frame, WIDGET_ADD_LABEL)
    if match is not None:
        return match.box
    for box in frame.boxes:
        if box.score >= DEFAULT_MIN_OCR_SCORE and 'add widget' in normalize(box.text):
            return box
    return None


def _wait_for_label(
    capture: CaptureSource,
    label: str,
    *,
    timeout: float,
    interval: float,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
    labels: list[str] | None = None,
) -> Snapshot | None:
    """Poll for one launcher label and keep every readable label for the report."""
    deadline = clock() + timeout
    while True:
        frame = _capture(capture)
        if labels is not None:
            _remember_labels(labels, frame)
        if contains_text(frame, label):
            return frame
        if clock() >= deadline:
            return None
        sleep(min(interval, max(0.0, deadline - clock())))


def _wait_for_widget_bound(
    probe: Callable[[], bool | None] | None,
    *,
    timeout: float,
    interval: float,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
    log: logging.Logger,
) -> bool | None:
    """Poll the binding probe; ``None`` stays unknown, never an assumed success."""
    if probe is None:
        return None
    deadline = clock() + timeout
    saw_unreadable = False
    while True:
        reading = _read_widget_presence(probe, log)
        if reading is True:
            return True
        if reading is None:
            saw_unreadable = True
        if clock() >= deadline:
            return None if saw_unreadable else False
        sleep(min(interval, max(0.0, deadline - clock())))


def _read_widget_presence(
    probe: Callable[[], bool | None] | None,
    log: logging.Logger,
) -> bool | None:
    """Read the binding probe without masking a stop or inventing an answer."""
    if probe is None:
        return None
    try:
        return probe()
    except RunAborted, RunInterrupted:
        raise
    except Exception as exc:
        log.warning('%s', _json({'event': 'widget_presence_failed', 'detail': f'{type(exc).__name__}: {exc}'}))
        return None


def _close_app_sheet(controller: Controller, capture: CaptureSource, attempt: _Attempt) -> None:
    """Close the app sheet with its visible ``Got it`` control when one is offered."""
    frame = _capture(capture)
    _remember_labels(attempt.labels, frame)
    got_it = find_text(frame, 'Got it')
    if got_it is not None:
        attempt.taps.append(
            controller.tap_box(
                got_it.box, why='close the widget sheet after the launcher item is ready', label='Got it'
            ),
        )


def _launch_from_widget(
    controller: Controller,
    capture: CaptureSource,
    *,
    timeout: float,
    interval: float,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
    app_foreground: Callable[[], bool | None] | None,
    labels: list[str],
    taps: list[TapRecord],
    log: logging.Logger,
) -> bool:
    """Open the home screen, find the placed widget and tap its live control."""
    found = _home_widget(
        controller,
        capture,
        timeout=timeout,
        interval=interval,
        clock=clock,
        sleep=sleep,
        labels=labels,
    )
    if found is None:
        log.warning(
            '%s',
            _json({'event': 'widget_home_not_found', 'detail': 'the placed widget was not on the first home pages'}),
        )
        return False
    _frame, box = found
    taps.append(
        controller.tap_box(box, why='start using the placed coins widget from the home screen', label=box.text),
    )
    deadline = clock() + timeout
    while True:
        frame = _capture(capture)
        _remember_labels(labels, frame)
        foreground = app_foreground() if app_foreground is not None else None
        if foreground is True:
            return True
        if (
            foreground is None
            and classify(frame).state is ScreenState.PAGE
            and classify_surface(frame) is not Surface.NON_APP
        ):
            return True
        if clock() >= deadline:
            return False
        sleep(min(interval, max(0.0, deadline - clock())))


def _home_widget(
    controller: Controller,
    capture: CaptureSource,
    *,
    timeout: float,
    interval: float,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
    labels: list[str],
) -> tuple[Snapshot, TextBox] | None:
    """Find the placed widget on the home pages, swiping left at most twice."""
    try:
        controller.press_key('KEYCODE_HOME', why='open the home screen to use the placed coins widget')
    except RunAborted, RunInterrupted:
        raise
    except Exception as exc:
        _capture_log(labels, f'home key failed: {type(exc).__name__}: {exc}')
        return None
    deadline = clock() + timeout
    pages = 0
    while True:
        frame = _capture(capture)
        _remember_labels(labels, frame)
        box = _widget_box(frame)
        if box is not None:
            return frame, box
        if clock() >= deadline:
            return None
        if pages >= MAX_HOME_PAGES:
            return None
        sleep(min(interval, max(0.0, deadline - clock())))
        # One page per wait window; a launcher with a different number of pages
        # terminates on the page bound rather than looping forever.
        controller.swipe(
            (frame.width * 0.8, frame.height * 0.5),
            (frame.width * 0.2, frame.height * 0.5),
            why='search the home pages for the placed coins widget',
            label='home pager',
            duration_ms=400,
        )
        pages += 1
        deadline = clock() + min(timeout, DEFAULT_WIDGET_TIMEOUT)


def _widget_box(frame: Snapshot) -> TextBox | None:
    """Return the widget's clickable hotspot, preferring ``Check in now``."""
    for label in WIDGET_HOME_MARKERS:
        match = find_text(frame, label)
        if match is not None:
            return match.box
    return None


def _remove_created_widget(
    controller: Controller,
    capture: CaptureSource,
    *,
    widget_present: Callable[[], bool | None] | None,
    interval: float,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
    log: logging.Logger,
    drags: list[DragRecord] | None = None,
) -> bool:
    """Drag the placed widget to Launcher3's ``Remove`` target and prove it left."""
    if widget_present is None:
        return False
    labels: list[str] = []
    found = _home_widget(
        controller,
        capture,
        timeout=max(DEFAULT_WIDGET_TIMEOUT, interval),
        interval=interval,
        clock=clock,
        sleep=sleep,
        labels=labels,
    )
    if found is None:
        log.warning('%s', _json({'event': 'widget_remove_not_found', 'detail': 'the widget was not on the home pages'}))
        return False
    frame, box = found
    target = (frame.width * WIDGET_REMOVE_TARGET[0], frame.height * WIDGET_REMOVE_TARGET[1])
    drag = controller.drag(
        box.center,
        target,
        why="drag the placed coins widget to Launcher3's Remove target",
        label='Coins widget',
        duration_ms=WIDGET_DRAG_MS,
    )
    if drags is not None:
        drags.append(drag)
    deadline = clock() + max(DEFAULT_WIDGET_TIMEOUT, interval)
    while True:
        reading = _read_widget_presence(widget_present, log)
        if reading is False:
            return True
        if clock() >= deadline:
            return False
        sleep(min(interval, max(0.0, deadline - clock())))


def _surface_failure(
    spec: AllowedTaskSpec,
    title: str,
    found: ScrollResult[TextBox],
    *,
    done_before: int,
    balance_before: float | None,
    stage: str,
    note: str | None = None,
    attempt: _Attempt,
) -> WidgetResult:
    """Name an unreadable boost frame instead of asserting the row is gone."""
    frame = found.last
    surface = classify_surface(frame)
    detail = (
        f'{title!r} could not be confirmed on the Coins boost list after {stage}: '
        f'surface={surface.value}; no widget control was tapped'
    )
    if note is not None:
        detail = f'{detail}; {note}'
    return _result(
        spec,
        title,
        WidgetOutcome.FAILED,
        verification='surface_incomplete' if is_boost_page(frame) else 'surface_lost',
        detail=detail,
        done_before=done_before,
        balance_before=balance_before,
        attempt=attempt,
    )


def _widget_failure(
    spec: AllowedTaskSpec,
    title: str,
    verification: str,
    detail: str,
    *,
    done_before: int,
    balance_before: float | None,
    attempt: _Attempt,
    balance_after: float | None = None,
    cleanup: bool = False,
) -> WidgetResult:
    """Build a failed result and include the cleanup outcome in its detail."""
    if cleanup:
        attempt.removed = True
    if attempt.removed:
        detail = f'{detail}; the placed widget was removed before returning'
    elif attempt.bound:
        detail = f'{detail}; remove the widget manually: {MANUAL_WIDGET_CLEANUP}'
    return _result(
        spec,
        title,
        WidgetOutcome.FAILED,
        verification=verification,
        detail=detail,
        done_before=done_before,
        balance_before=balance_before,
        balance_after=balance_after,
        attempt=attempt,
    )


def _result(
    spec: AllowedTaskSpec,
    title: str,
    outcome: WidgetOutcome,
    *,
    verification: str,
    detail: str,
    done_before: int,
    done_after: int | None = None,
    balance_before: float | None = None,
    balance_after: float | None = None,
    attempt: _Attempt | None = None,
    recorded: bool = False,
) -> WidgetResult:
    evidence = attempt if attempt is not None else _Attempt(labels=[], taps=[], drags=[])
    return WidgetResult(
        key=spec.key,
        title=title,
        outcome=outcome,
        verification=verification,
        detail=detail,
        limit=spec.max_per_run,
        done_today_before=done_before,
        done_today_after=done_before if done_after is None else done_after,
        balance_before=balance_before,
        balance_after=balance_after,
        modal_labels=tuple(evidence.labels),
        taps=tuple(evidence.taps),
        drags=tuple(evidence.drags),
        recorded=recorded,
        widget_created=evidence.created,
        widget_bound=evidence.bound,
        widget_launched=evidence.launched,
        widget_removed=evidence.removed,
    )


def _log_result(logger: logging.Logger, result: WidgetResult) -> None:
    logger.info('%s', _json({'event': 'widget_task', **result.as_dict()}))


def _json(fields: dict[str, object]) -> str:
    return json.dumps(fields, separators=(',', ':'), sort_keys=True, default=str)


def _capture_log(labels: list[str], detail: str) -> None:
    """Keep a failed home-key attempt in the report without inventing a frame."""
    labels.append(detail)
