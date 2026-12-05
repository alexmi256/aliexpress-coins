"""One night's work: hygiene, route, roster walk, budgets and a report (#29).

The engine is deliberately a coordinator. It does not tap a new path, parse a
new row or classify a new screen: it calls the existing sign-in, browse, quiz,
surprise-item and notification executors, and it hands each one the roster row it
was allowed to run. The surface functions (#22/#38/#43) decide what is allowed
and what is still available.

The walk is an outer loop (#123): after every real attempt the roster is
re-enumerated, and the next pass dispatches anything still allowed. Selection
uses an explicit cost order (:data:`_CATEGORY_COST`), not the reading order in
which the frame happened to enumerate its rows (#131). The loop is bounded by
progress, not a fixed pass count (#141): another sweep is allowed while the pass
dispatched a row or revealed new dispatchable rows, and the walk stops after
:data:`MAX_NO_PROGRESS_PASSES` consecutive sweeps that did neither. Four bounds
keep it finite:

* ``AECOINS_MAX_TASKS_PER_RUN`` is the task budget, counted in dispatches;
* ``AECOINS_RUN_BUDGET_SECONDS`` is the wall-clock budget, checked before every
  dispatch, after every completion, and at the running task's clock/sleep/capture
  seams so a task cannot overrun it silently;
* ``AECOINS_MAX_PASSES`` is the absolute ceiling on full re-enumerated sweeps,
  a backstop for a surface that keeps changing without progress;
* ``AECOINS_MAX_TASK_ATTEMPTS`` blacklists one task for the rest of the day.

Selection never inherits OCR reading order. Eligible rows are ordered by
category cost (:data:`_CATEGORY_COST`), then catalogue key, then case-folded
title and subtitle; :func:`_next_entry` takes the first row under that rule. The
roster itself stays in reading order for ``roster.jsonl`` and diagnostics.

When any bound stops the walk, every row still eligible under the daily,
blacklist, block and settle rules is written to the report with the bound that
stopped it, including repeatable rows already completed once and retryable rows
already attempted. The final ``finally`` asks the existing return route to prove
the coins page, so a budget stop is still a clean stop.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from typing import Any, Protocol, cast

from aliexpress_coins.control.controller import Controller
from aliexpress_coins.control.device import AdbInputDevice
from aliexpress_coins.control.errors import PopupUnclosable
from aliexpress_coins.control.popups import DismissReport, PopupCorpus, dismiss_after, load_popup_corpus
from aliexpress_coins.perception.artifacts import ArtifactStore
from aliexpress_coins.perception.capture import AdbSnapshotter
from aliexpress_coins.perception.errors import FrameDecodeError, SnapshotError, StateTimeout
from aliexpress_coins.perception.matching import normalize
from aliexpress_coins.perception.ocr import RapidOcrEngine
from aliexpress_coins.perception.snapshot import Snapshot
from aliexpress_coins.perception.state import CaptureSource, ScreenState, classify
from aliexpress_coins.perception.templates import TemplateStore, load_templates
from aliexpress_coins.perception.waits import wait_for_text, wait_until_stable
from aliexpress_coins.runner.config import MAX_TASK_DISPATCHES, RunConfig
from aliexpress_coins.runner.device import AdbDevice, HygieneDevice, WidgetLinkResult
from aliexpress_coins.runner.errors import AppLoggedOut, ConfigError, RunBudgetExceeded, RunInterrupted
from aliexpress_coins.runner.failures import (
    Failure,
    FailureCode,
    RetryScope,
    classify_exception,
    failure,
    retry_delay,
    task_failure,
)
from aliexpress_coins.runner.levels import SKIPPED_ROW_LOG_LEVEL, run_log_level, task_log_level
from aliexpress_coins.runner.notify import Notification, NotificationSink, build_notifier
from aliexpress_coins.runner.recording import FailureRecorder
from aliexpress_coins.runner.report import (
    RecoveryRecord,
    RunEventLog,
    RunReport,
    RunStatus,
    TaskRecord,
    prune_runs,
)
from aliexpress_coins.runner.safety import (
    _SAFETY_GUARD_ATTRIBUTE,
    UNEXPECTED_SCREEN_LIMIT,
    AbortCode,
    RunAborted,
    SafetyGuard,
    ScreenReport,
    _screen_report,
    guard_of_capture,
    unwrap_capture,
)
from aliexpress_coins.runner.state import (
    DailySnapshot,
    DailyStateStore,
    FamilyObservationStore,
    NightOutcome,
    NightRecord,
)
from aliexpress_coins.tasks.browse import PAGE_DID_NOT_LOAD, return_to_coins_page, run_browse_task
from aliexpress_coins.tasks.catalogue import AllowedTaskSpec, TaskCatalogue, TaskCategory, load_task_catalogue
from aliexpress_coins.tasks.discovery import (
    DEFAULT_BOOST_INTERVAL,
    DEFAULT_BOOST_TIMEOUT,
    CoinPageWait,
    DiscoveryRoute,
    Roster,
    RosterEntry,
    RosterLog,
    RosterObservation,
    RosterObserver,
    collect_roster,
    discover_roster,
    enumerate_roster,
    merge_rosters,
    open_boost_list,
    wait_for_coin_page,
)
from aliexpress_coins.tasks.dispatch import (
    DispatchGate,
    PolicyRefused,
    authorization_of,
)
from aliexpress_coins.tasks.families import FamilyEvidence
from aliexpress_coins.tasks.notifications import (
    AppOpsPermissionProbe,
    PermissionGrant,
    PermissionReading,
    PmGrant,
    run_notifications_task,
)
from aliexpress_coins.tasks.quiz import run_quiz_task
from aliexpress_coins.tasks.search import run_search_task
from aliexpress_coins.tasks.shortcut import run_shortcut_visit_task
from aliexpress_coins.tasks.signin import claim_daily_signins, read_coin_balance

# ``is_coin_page`` is the one structural identity; do not re-spell it here (#215).
from aliexpress_coins.tasks.surface import (
    RouteFirer,
    Surface,
    SurfaceRoute,
    classify_surface,
    is_coin_page,
    is_logged_out,
)
from aliexpress_coins.tasks.surprise import run_surprise_task

__all__ = [
    'DISPATCH_TABLE',
    'KNOWN_GOOD_SURFACES',
    'MAX_NO_PROGRESS_PASSES',
    'RESET_ATTEMPTS',
    'TASK_RECOVERY_ATTEMPTS',
    'DayRefreshResult',
    'EngineResult',
    'ResetResult',
    'RunContext',
    'StopSignal',
    'TaskBudget',
    'is_known_good_coins_page',
    'make_live_context',
    'resolve_task_budget',
    'run_once',
]

LOG = logging.getLogger('aliexpress_coins.runner.engine')


class StopSignal(Protocol):
    """The stop flag the engine and the live seams consult."""

    def is_set(self) -> bool:
        """Whether a stop has been requested."""
        ...

    def wait(self, timeout: float | None = None) -> bool:
        """Block at most ``timeout`` seconds; true when stopped."""
        ...


class _NeverStop:
    def is_set(self) -> bool:
        return False

    def wait(self, timeout: float | None = None) -> bool:
        del timeout
        return False


def _utc_now() -> datetime:
    return datetime.now(UTC)


class ExecutorResult(Protocol):
    """The common fields of the four executor result values."""

    @property
    def completed(self) -> bool:
        """Whether the screen proved the work and state was recorded."""
        ...

    @property
    def verification(self) -> str:
        """The evidence that decided the outcome."""
        ...

    @property
    def detail(self) -> str:
        """The report-safe sentence."""
        ...

    @property
    def outcome(self) -> StrEnum:
        """The executor's own outcome value."""
        ...

    def as_dict(self) -> dict[str, Any]:
        """The full executor result for ``run.json``."""
        ...


@dataclass(frozen=True, slots=True)
class EngineResult:
    """One dispatched row, normalised across the five executor result types."""

    outcome: str
    verification: str
    detail: str
    completed: bool
    payload: dict[str, Any]
    failure: Failure | None = None
    acted: bool = False

    def as_dict(self) -> dict[str, Any]:
        """Render the normalised result for the report."""
        return {
            'outcome': self.outcome,
            'verification': self.verification,
            'detail': self.detail,
            'completed': self.completed,
            'payload': self.payload,
            'failure': None if self.failure is None else self.failure.as_dict(),
            'acted': self.acted,
        }


@dataclass(frozen=True, slots=True)
class TaskBudget:
    """How many dispatches this night may make, and why (#166).

    ``need`` is the catalogue's safe worst case: every allowed family may
    complete ``max_per_run`` rounds, and each round may spend up to
    ``max_task_attempts`` dispatches before a success resets the failure streak.
    ``configured`` is the operator's explicit cap, or ``None`` when the run
    derived its allowance from the catalogue. ``ceiling`` is the unconditional
    backstop, so even a pathological catalogue terminates.
    """

    limit: int
    need: int
    ceiling: int
    configured: int | None
    max_task_attempts: int

    @property
    def derived(self) -> bool:
        """Whether the limit came from the catalogue rather than the operator."""
        return self.configured is None

    @property
    def below_need(self) -> bool:
        """Whether an explicit cap is smaller than the catalogue's safe need."""
        return self.configured is not None and self.configured < self.need

    def as_dict(self) -> dict[str, int | None]:
        """Render the budget for the report and structured log."""
        return {
            'limit': self.limit,
            'derived_need': self.need,
            'configured': self.configured,
            'absolute_ceiling': self.ceiling,
            'max_task_attempts': self.max_task_attempts,
        }

    def describe_stop(self) -> str:
        """Name the cap and the derived need when it stops the walk."""
        head = f'task budget of {self.limit} dispatch(es) exhausted'
        attempts = f'up to {self.max_task_attempts} attempt(s) per round'
        if self.configured is not None and self.configured > self.ceiling:
            return (
                f'{head}; the absolute ceiling is the reason: AECOINS_MAX_TASKS_PER_RUN={self.configured} '
                f"is above the {self.ceiling}-dispatch backstop; the catalogue's derived need was "
                f'{self.need} dispatch(es) ({attempts})'
            )
        if self.below_need:
            return (
                f"{head}; the configured cap is the reason: the catalogue's derived need was "
                f'{self.need} dispatch(es) ({attempts}), so AECOINS_MAX_TASKS_PER_RUN={self.configured} '
                'is below a legitimate day'
            )
        if self.need > self.ceiling:
            return (
                f"{head}; the absolute ceiling is the reason: the catalogue's derived need was "
                f"{self.need} dispatch(es) ({attempts}), above AECOINS_MAX_TASKS_PER_RUN's "
                f'{self.ceiling}-dispatch backstop'
            )
        return (
            f"{head}; the catalogue's derived need was {self.need} dispatch(es) ({attempts}), "
            'so the night used the full worst-case allowance'
        )


def resolve_task_budget(
    config: RunConfig,
    catalogue: TaskCatalogue,
    *,
    max_tasks: int | None = None,
) -> TaskBudget:
    """Derive the task allowance and apply the absolute ceiling (#166).

    An explicit ``max_tasks`` argument (a manual/dry-run override) wins over the
    configuration. An explicit environment cap is honoured up to
    :data:`MAX_TASK_DISPATCHES`; leaving it unset uses the catalogue's derived
    need. The caller warns when the configured value is below that need, because
    the cap can then skip a row a legitimate day would have claimed.
    """
    configured = config.max_tasks if max_tasks is None else max_tasks
    if configured is not None and configured < 1:
        raise ValueError(f'max_tasks must be positive, got {configured!r}')
    need = sum(spec.max_per_run * config.max_task_attempts for spec in catalogue.allowed)
    limit = min(MAX_TASK_DISPATCHES, need if configured is None else configured)
    return TaskBudget(
        limit=limit,
        need=need,
        ceiling=MAX_TASK_DISPATCHES,
        configured=configured,
        max_task_attempts=config.max_task_attempts,
    )


MIN_COVERAGE_SAMPLES = 2
"""A finished night needs more than one readable photograph of a rotating sheet (#149/#165)."""

COVERAGE_STALE_SAMPLES = 3
"""How many consecutive samples may add no family before the union is called stable."""

COVERAGE_SAMPLES_PER_FAMILY = 3
"""How many fresh samples each catalogue family is allowed before the backstop (#177).

The stability rule already stops ordinary sampling after
:data:`COVERAGE_STALE_SAMPLES` samples add nothing. This multiplier is only the
backstop for a sheet that keeps showing new families: a family can be hidden
behind two consecutive rotation windows and still appear in the third. Deriving
the bound from the catalogue's executor families keeps it independent of passes
and dispatches, which measure different work.
"""

MAX_COVERAGE_SAMPLES = 64
"""The absolute cap on fresh coverage samples in one night (#177).

This is a backstop for a pathological catalogue, not the sampling bound. The
effective bound is derived from the catalogue by
:func:`_coverage_sample_limit`; the wall-clock budget is the honest limit when a
large, genuinely rotating catalogue needs many samples. Hitting this cap while
the union is still growing is reported as ``sample_bound_mid_growth``, not as an
incomplete read.
"""


@dataclass(slots=True)
class _CoverageTracker:
    """Prove a rotating sheet was sampled to a stable, readable union (#165).

    Whole-sample equality is neither necessary (the sheet rotates) nor
    sufficient (a stable but small window can omit a claimable family). The
    night's evidence is instead the union of family identities across fresh
    samples: sampling ends when the union covers every claimable family, or
    when an explicit number of samples adds no new family. A sample that is
    unreadable or whose fresh open was not confirmed does not make the union
    trustworthy. ``stable_samples`` is the trailing run of readable samples
    that added no new identity.
    """

    sample_limit: int
    samples: int = 0
    attempts: int = 0
    stable_samples: int = 0
    union_sizes: list[int] = field(default_factory=list)
    growth: list[int] = field(default_factory=list)
    sample_families: list[tuple[str, ...]] = field(default_factory=list)
    first_seen: dict[str, int] = field(default_factory=dict)
    seen_keys: set[str] = field(default_factory=set)
    last_readable: bool = False
    last_incomplete: bool = False
    last_complete: bool = False
    complete_samples: int = 0
    any_unreadable: bool = False
    any_incomplete: bool = False
    stop_reason: str = 'not_started'

    def record(self, roster: Roster, union: Roster) -> None:
        """Record one readable sample and the union it produced."""
        self.attempts += 1
        self.samples += 1
        self.last_readable = True
        self.last_incomplete = roster.incomplete
        unreadable = bool(
            roster.unreadable_count
            or roster.scroll_surface_lost
            or roster.scroll_surface_unconfirmed
            or roster.scroll_start_unconfirmed
            or roster.surface_variant
            in {
                Surface.UNKNOWN,
                Surface.EMPTY_BOOST,
                Surface.NON_APP,
                Surface.ROWS_ABSENT,
            }
        )
        self.any_unreadable = self.any_unreadable or unreadable
        self.last_complete = not unreadable and roster.enumeration_complete
        if self.last_complete:
            self.complete_samples += 1
        else:
            self.any_incomplete = True
        before = len(self.first_seen)
        sample: set[str] = set()
        for entry in roster.allowed_entries:
            identity = entry.key or entry.rule or normalize(entry.title)
            sample.add(identity)
            if identity not in self.first_seen:
                self.first_seen[identity] = self.samples
        for entry in roster.denied_entries:
            identity = entry.rule or normalize(entry.title)
            sample.add(identity)
            if identity not in self.first_seen:
                self.first_seen[identity] = self.samples
        self.sample_families.append(tuple(sorted(sample)))
        added = len(self.first_seen) > before
        self.growth.append(len(self.first_seen) - before)
        if unreadable:
            self.stable_samples = 0
        else:
            self.stable_samples = 0 if added or self.samples == 1 else self.stable_samples + 1
        self.union_sizes.append(len(union.entries))
        self.seen_keys = {entry.key for entry in union.allowed_entries if entry.key is not None}

    def record_failure(self) -> None:
        """Record a fresh open that did not produce a readable roster."""
        self.attempts += 1
        self.last_readable = False
        self.last_incomplete = True
        self.last_complete = False
        self.any_unreadable = True
        self.any_incomplete = True
        self.stable_samples = 0

    def enumerated(self) -> bool:
        """Whether this night holds a complete, bottomed-out sheet read (#181).

        A complete sample reached the bottom of the list with no lost surface,
        unreadable row or card-structure failure. The evidence is that
        enumeration, not how many samples the stability rule happened to take.
        One bad sample in the history still voids the proof: a partially-read
        sheet must never turn an absent family into "no more rounds today".
        """
        return self.complete_samples > 0 and self.last_complete and not self.any_incomplete and not self.any_unreadable

    def reached(self, required: Collection[str]) -> bool:
        """Whether the union has seen every currently claimable family."""
        return all(key in self.seen_keys for key in required)

    def unseen(self, required: Collection[str]) -> tuple[str, ...]:
        """The claimable families absent from every readable sample so far."""
        return tuple(key for key in required if key not in self.seen_keys)

    def wants_sample(self, required: Collection[str]) -> bool:
        """Whether another fresh sample can still improve the completion proof."""
        if self.samples >= MIN_COVERAGE_SAMPLES and self.reached(required):
            return False
        if self.attempts >= self.sample_limit:
            return False
        return not (self.stable_samples >= COVERAGE_STALE_SAMPLES and self.samples >= MIN_COVERAGE_SAMPLES)

    def bound_hit_mid_growth(self, required: Collection[str]) -> bool:
        """Whether the total-sample backstop stopped before coverage or stability (#177)."""
        return (
            self.stop_reason == 'total_sample_bound'
            and not self.reached(required)
            and self.stable_samples < COVERAGE_STALE_SAMPLES
        )

    def finish(self, required: Collection[str]) -> None:
        """Name why sampling stopped, without claiming a bound the union disproves."""
        if not self.last_readable and self.attempts:
            self.stop_reason = 'unreadable_surface'
        elif self.any_unreadable:
            self.stop_reason = 'unreadable_history'
        elif self.samples >= MIN_COVERAGE_SAMPLES and self.reached(required):
            self.stop_reason = 'coverage_reached'
        elif self.stable_samples >= COVERAGE_STALE_SAMPLES and self.samples >= MIN_COVERAGE_SAMPLES:
            # Evidence of stability outranks the backstop when both apply: a
            # ceiling reached on a stable union is not a mid-growth stop.
            self.stop_reason = 'stable_sample_bound'
        elif self.attempts >= self.sample_limit:
            self.stop_reason = 'total_sample_bound'
        else:
            self.stop_reason = 'run_ended'

    def assessed(self, required: Collection[str]) -> bool:
        """Whether the union is a trustworthy completeness proof."""
        return (
            self.samples >= MIN_COVERAGE_SAMPLES
            and self.last_readable
            and not self.last_incomplete
            and not self.any_unreadable
            and (self.reached(required) or self.stable_samples >= COVERAGE_STALE_SAMPLES)
        )

    def sample_reason(self, required: Collection[str], union: Roster) -> str:
        """The logged reason for the next fresh coverage sample."""
        unseen = self.unseen(required)
        missing = ', '.join(repr(key) for key in unseen) if unseen else 'none'
        return (
            f'coverage sample {self.attempts + 1}/{self.sample_limit}: '
            f'union has {len(union.entries)} row(s); '
            f'{self.stable_samples} sample(s) without a new family; unseen claimable: {missing}'
        )

    def stop_detail(self, required: Collection[str]) -> str:
        """The numeric explanation of why sampling stopped."""
        unseen = self.unseen(required)
        missing = ', '.join(repr(key) for key in unseen)
        if self.stop_reason == 'coverage_reached':
            return f'coverage reached after {self.samples} readable sample(s)'
        if self.stop_reason == 'stable_sample_bound':
            detail = (
                f'sample bound after {self.stable_samples} sample(s) added no new family '
                f'({self.samples} readable sample(s) of at most {self.sample_limit})'
            )
        elif self.stop_reason == 'total_sample_bound':
            growth = ' -> '.join(str(count) for count in self.growth) if self.growth else 'not recorded'
            detail = (
                f'sample bound of {self.sample_limit} reached with the union still growing '
                f'({self.samples} readable sample(s); new families per sample: {growth})'
            )
            if self.bound_hit_mid_growth(required):
                detail = f'{detail}; bound hit mid-growth'
        elif self.stop_reason == 'incomplete_roster':
            return f'the read was incomplete after {self.samples} readable sample(s)'
        elif self.stop_reason == 'unreadable_surface':
            return (
                f'the last fresh open was unreadable after {self.attempts} attempt(s) '
                f'({self.samples} readable sample(s))'
            )
        elif self.stop_reason == 'unreadable_history':
            detail = f'an earlier sample was unreadable ({self.samples} readable sample(s))'
            if missing:
                detail = f'{detail}; claimable but unseen: {missing}'
            return detail
        else:
            return f'sampling stopped after {self.samples} readable sample(s)'
        if missing:
            detail = f'{detail}; claimable but unseen: {missing}'
        return detail


def _coverage_sample_limit(
    *,
    claimable_families: int | None = None,
    max_passes: int | None = None,
    task_limit: int | None = None,
) -> int:
    """Derive the sampling backstop from the catalogue, not another budget (#177).

    ``claimable_families`` is the number of catalogue families this build can
    dispatch. A rotating sheet gets :data:`COVERAGE_SAMPLES_PER_FAMILY` samples
    per family before the absolute backstop applies. ``max_passes`` and
    ``task_limit`` are accepted only for callers written before #177 and are
    deliberately ignored: passes and dispatches measure different work and must
    never clamp sampling. With no family count the absolute backstop is used.
    """
    if claimable_families is None:
        return MAX_COVERAGE_SAMPLES
    if claimable_families < 0:
        raise ValueError(f'claimable_families must not be negative, got {claimable_families!r}')
    derived = max(MIN_COVERAGE_SAMPLES, claimable_families * COVERAGE_SAMPLES_PER_FAMILY)
    return min(MAX_COVERAGE_SAMPLES, derived)


def _coverage_family_count(catalogue: TaskCatalogue) -> int:
    """How many catalogue families this runner can actually dispatch (#177)."""
    return sum(1 for spec in catalogue.allowed if spec.category in _EXECUTORS)


@dataclass(slots=True)
class RunContext:
    """Everything one night's engine may use, with every live seam injectable."""

    config: RunConfig
    capture: CaptureSource
    corpus: PopupCorpus
    catalogue: TaskCatalogue
    hygiene: HygieneDevice
    navigate: RouteFirer
    state: DailyStateStore
    fire_widget_link: Callable[[], WidgetLinkResult] | None = None
    app_foreground: Callable[[], bool | None] | None = None
    warm_start: Callable[[], None] | None = None
    cold_start: Callable[[], None] | None = None
    shortcut_present: Callable[[], bool | None] | None = None
    launch_shortcut: Callable[[], None] | None = None
    remove_shortcut: Callable[[], None] | None = None
    controller: Controller | None = None
    controller_factory: Callable[[Snapshot], Controller] | None = None
    observer: RosterObserver | None = None
    family_store: FamilyObservationStore | None = None
    templates: TemplateStore | None = None
    scroll_rosters: bool = True
    start_normalisation: bool = True
    task_recovery: bool = True
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep
    wall_clock: Callable[[], datetime] = _utc_now
    stop: StopSignal = field(default_factory=_NeverStop)
    logger: logging.Logger | None = None
    notifier: NotificationSink | None = None
    gate: DispatchGate | None = None
    safety: SafetyGuard | None = None
    record_round_grid: Callable[[int, Snapshot], None] | None = None
    record_foreground_loss: Callable[[str, Snapshot], None] | None = None
    notification_permission_probe: Callable[[], PermissionReading] | None = None
    notification_permission_grant: Callable[[], PermissionGrant] | None = None


_EXECUTORS: frozenset[TaskCategory] = frozenset(
    {
        TaskCategory.SIGN_IN,
        TaskCategory.QUIZ,
        TaskCategory.BROWSE,
        TaskCategory.BROWSE_WAIT,
        TaskCategory.ITEM_TAP,
        TaskCategory.SHORTCUT_VISIT,
        TaskCategory.NOTIFICATION,
    },
)

DISPATCH_TABLE: dict[TaskCategory, str] = {
    TaskCategory.SIGN_IN: 'sign-in',
    TaskCategory.QUIZ: 'quiz',
    TaskCategory.BROWSE: 'search',
    TaskCategory.BROWSE_WAIT: 'browse-and-wait',
    TaskCategory.ITEM_TAP: 'surprise-items',
    TaskCategory.SHORTCUT_VISIT: 'shortcut-visit',
    TaskCategory.NOTIFICATION: 'notifications',
}
"""The catalogue categories this engine can dispatch, and their executor names.

The measured `Visit the page via coins shortcut` row is dispatchable through its
own executor. The older `shortcut`/`widget` setup families remain absent: their
launcher-item actions are reported as skipped rather than guessed at. The widget
row still has no executor, but #205 fires the captured widget visit once per run
as a run-scoped action, outside the roster and dispatch accounting.
"""

TASK_RECOVERY_ATTEMPTS = UNEXPECTED_SCREEN_LIMIT
"""How many shortcut entries a task's failed screen gets before the run aborts.

The same number as the sighting limit keeps the rule easy to state: three
sightings fail the task, three unsuccessful returns fail the night (#83).
"""

RESET_ATTEMPTS = TASK_RECOVERY_ATTEMPTS
"""How many shortcut entries one task reset to the known-good coins page may spend.

A reset is the default recovery for every retryable task failure (#168), so it
uses the same bounded route budget as the existing unexpected-screen recovery:
three entries, each with its own poll deadline, then a named run abort. It never
loops on the wall-clock budget.
"""

KNOWN_GOOD_SURFACES = frozenset({Surface.ROWS_PRESENT, Surface.ROWS_ABSENT, Surface.INLINE_SUMMARY})
"""The coins-page variants a reset may call known-good (#168).

The shortcut deep link lands on the coin page, not the rotating boost sheet and
not "whatever a BACK left behind". A page with rows, its honest zero-row
variant, and the 2026-11-29 four-row summary are all the coin page. The summary
is not a dispatch source, but it is a valid place from which to open the sheet.
"""

_RECOVERABLE_SURFACES = KNOWN_GOOD_SURFACES | {Surface.BOOST_PAGE}
"""Surface variants that prove a surface restart re-established usable work.

The coin page and the populated boost sheet are the task surfaces a restart can
land on. A launcher, unknown page, empty boost load fault or incomplete read is
reported ``still_failed`` instead of claiming the recovery succeeded (#168).
"""

_RESET_RETRYABLE_CODES = frozenset(
    {
        FailureCode.TASK_UNVERIFIED,
        FailureCode.NAVIGATION_FAILED,
    },
)
"""Named task failures a reset can plausibly fix.

These are navigation and state faults: a misrouted BACK, a wrong/absent surface,
a foreground loss, an unverified task or an unreadable balance that makes the
outcome unprovable. Policy refusals, genuinely absent controls, already-claimed
rows and excluded families never reach a ``failed`` dispatch, so they cannot be
retried by this rule.
"""

_NON_RETRYABLE_VERIFICATIONS = frozenset(
    {
        'not_found',
        'search_field_not_found',
        'options_not_found',
        'go_back_not_found',
        'shortcut_sheet_absent',
        'launcher_shortcut_not_found',
        'policy',
        'daily_limit',
        'already_done',
        'row_complete',
        'grant_unavailable',
        'grant_not_observed',
    },
)
"""Outcomes a reset cannot fix, even when the taxonomy calls them retryable.

A reset changes navigation and surface state. It cannot make a control the app
did not render appear, cannot turn a policy refusal into an allowed action and
cannot improve an already-claimed row. Those are recorded once, not retried into
a loop (#168).
"""


@dataclass(frozen=True, slots=True)
class ResetResult:
    """What one reset attempt to the known-good coins page proved."""

    recovered: bool
    attempts: int
    detail: str
    surface: str | None = None
    state: str | None = None
    snapshot: Snapshot | None = None
    history: tuple[str, ...] = ()
    navigations: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, object]:
        """Render the reset evidence without carrying the frame in ``run.json``."""
        return {
            'outcome': 'recovered' if self.recovered else 'still_failed',
            'attempts': self.attempts,
            'surface': self.surface,
            'state': self.state,
            'detail': self.detail,
            'history': list(self.history),
            'navigations': list(self.navigations),
        }


@dataclass(frozen=True, slots=True)
class DayRefreshResult:
    """What one forced reload at the local-day boundary proved (#178).

    A stale foreground coin page is still a coin page, so surface
    classification cannot tell it from today's page. This result carries the
    evidence that the reload actually replaced the frame: a loading frame, a
    changed balance, a changed roster/badge, or a badge that differs from
    yesterday's stored completion set. ``proved`` false means the frame must
    not be treated as today's roster.
    """

    attempted: bool
    proved: bool
    evidence: str | None
    detail: str
    attempts: int = 0
    cold_start: bool = False
    before_balance: float | None = None
    after_balance: float | None = None
    surface: str | None = None
    snapshot: Snapshot | None = field(default=None, compare=False)

    def as_dict(self) -> dict[str, object]:
        """Render the evidence for the report without carrying the frame."""
        return {
            'attempted': self.attempted,
            'proved': self.proved,
            'evidence': self.evidence,
            'detail': self.detail,
            'attempts': self.attempts,
            'cold_start': self.cold_start,
            'before_balance': self.before_balance,
            'after_balance': self.after_balance,
            'surface': self.surface,
        }


def is_known_good_coins_page(snapshot: Snapshot) -> bool:
    """Whether ``snapshot`` is the settled coins page a reset promises (#168).

    The surface classifier must name the coin page's rows-present or rows-absent
    variant, and the frame classifier must not still be loading, covered by a
    modal, unknown or dead. A boost sheet, product page, checkout sheet, launcher
    or signed-out prompt is deliberately not known-good.
    """
    if is_logged_out(snapshot):
        return False
    if classify_surface(snapshot) not in KNOWN_GOOD_SURFACES:
        return False
    return classify(snapshot).state not in (
        ScreenState.LOADING,
        ScreenState.POPUP,
        ScreenState.UNKNOWN,
        ScreenState.ERROR,
    )


MAX_NO_PROGRESS_PASSES = 2
"""How many consecutive sweeps may dispatch and reveal nothing before the walk stops.

A repeatable family needs one re-enumerated sweep per round because completing a
round reveals the next, so the useful pass bound is the roster's progress rather
than a fixed count (#141). One idle sweep is tolerated so a surface restart gets
a chance to recover; a second one ends the walk as ``budget`` while any still
dispatchable row is named in the detail.
"""

_RETRYABLE_SKIP_VERIFICATIONS = frozenset({'row_vanished'})
"""Skips that mean the roster was stale, not that the app finished the task.

A ``row_vanished`` skip is re-enumerated and may be dispatched again in a later
pass. ``row_complete``, ``daily_limit`` and ``already_done`` are terminal: the
app or the day has already accounted for the row.
"""

_SIGNIN_KEYS = frozenset({'daily_checkin', 'boost_checkin'})
"""Catalogue keys the combined sign-in executor can claim in one dispatch.

The streak and the boost row are independent claims behind one task record, so
a failure on either key must be judged against both daily counters (#143).
"""

_CATEGORY_COST: dict[TaskCategory, int] = {
    TaskCategory.SIGN_IN: 0,
    TaskCategory.QUIZ: 1,
    TaskCategory.BROWSE: 2,
    TaskCategory.ITEM_TAP: 3,
    TaskCategory.BROWSE_WAIT: 4,
    TaskCategory.NOTIFICATION: 5,
    TaskCategory.SHORTCUT_VISIT: 6,
}
"""How expensive one attempt is expected to be, cheapest first.

The walk is bounded, so *which* rows are left undone when a budget or pass ends
must be a policy, not whichever row OCR happened to put at the bottom. The
ranking is deliberately coarse and independent of the frame:

* ``sign_in`` is one tap and the most reliable coin;
* ``quiz`` is one page transition;
* ``browse`` is one submitted search on the landing page;
* ``item_tap`` needs several item taps and BACKs;
* ``browse_wait`` must sit out a timer before it can be collected;
* ``notification`` crosses into an OS dialog and is the least predictable;
* ``shortcut_visit`` also crosses into an OS surface: its measured ``GO`` opens
  the ``Create shortcut`` sheet, and the observed credit needed a launcher
  launch, so it ranks last among dispatchable work.

Only categories this engine can dispatch are ranked here; a rank for an
unreachable category would be dead policy. An unsupported row still has to be
ordered in reports and dry-run skips, so it sorts after every dispatchable
category without pretending to have a cost of its own. Within a cost rank the
catalogue key is stable across runs; the title and subtitle only break the rare
tie where OCR enumerated two rows for the same family. Reading order is not part
of the key.
"""


def make_live_context(
    config: RunConfig,
    *,
    stop: StopSignal,
    wall_clock: Callable[[], datetime] = _utc_now,
    logger: logging.Logger | None = None,
) -> RunContext:
    """Build the real adb/OCR context, after the configuration has been read.

    The sleeping, capture and navigation seams are wrapped so a SIGTERM raises
    :class:`RunInterrupted` at the next seam instead of letting a long executor
    keep tapping through the container's five-second stop grace period.
    """
    if config.device is None:
        raise ConfigError('AECOINS_DEVICE is not set; a live run needs a device serial')

    log = logger if logger is not None else LOG
    sleep = _guarded_sleep(stop)
    snapshotter = AdbSnapshotter(
        config.device,
        ocr=RapidOcrEngine(),
        clock=wall_clock,
    )
    device = AdbDevice(
        config.device,
        app_settle_seconds=config.app_settle_seconds,
        settle=sleep,
    )
    capture = _retrying_capture(
        _guarded_call(snapshotter.capture, stop),
        sleep=sleep,
        logger=log,
        check_connected=device.check_connected,
    )
    foreground = _guarded_call(device.is_app_foreground, stop)
    warm_start = _guarded_call(device.warm_start, stop)
    cold_start = _guarded_call(getattr(device, 'cold_start', device.warm_start), stop)
    fire_route = _guarded_call(device.navigate, stop)
    fire_widget = _guarded_call(device.fire_widget_link, stop)
    read_shortcut = _guarded_call(device.coins_shortcut_pinned, stop)
    launch_shortcut_call = _guarded_call(device.launch_coins_shortcut, stop)
    remove_shortcut_call = _guarded_call(device.clear_app_shortcuts, stop)

    def shortcut_present() -> bool | None:
        return cast(bool | None, read_shortcut())

    def launch_shortcut() -> None:
        launch_shortcut_call()

    def remove_shortcut() -> None:
        remove_shortcut_call()

    def navigate(route: SurfaceRoute) -> None:
        if route is SurfaceRoute.SHORTCUT and foreground() is False:
            # False proves another app is foregrounded. None is unreadable, not
            # a loss: a warm start there would add a settle and relaunch the app
            # on every route. Browse recovery forces its own warm start from
            # screenshot NON_APP evidence even when the probe is unreadable.
            warm_start()
        fire_route(route)

    navigate = _guarded_call(navigate, stop)
    corpus = load_popup_corpus(config.corpus_path)
    catalogue = load_task_catalogue(config.catalogue_path)
    templates = load_templates(corpus)
    state = DailyStateStore(
        config.state_dir,
        clock=lambda: wall_clock().astimezone(config.timezone),
        logger=log,
    )
    input_device = AdbInputDevice(config.device)
    notification_permission_probe = AppOpsPermissionProbe(config.device)
    notification_permission_grant = PmGrant(config.device)

    def controller_for(frame: Snapshot) -> Controller:
        return Controller.from_frame(
            input_device,
            frame,
            dry_run=config.dry_run,
            logger=log,
        )

    return RunContext(
        config=config,
        capture=capture,
        corpus=corpus,
        catalogue=catalogue,
        hygiene=device,
        navigate=navigate,
        fire_widget_link=fire_widget,
        app_foreground=foreground,
        warm_start=warm_start,
        cold_start=cold_start,
        shortcut_present=shortcut_present,
        launch_shortcut=launch_shortcut,
        remove_shortcut=remove_shortcut,
        state=state,
        controller_factory=controller_for,
        templates=templates,
        clock=time.monotonic,
        sleep=sleep,
        wall_clock=wall_clock,
        stop=stop,
        logger=log,
        notifier=build_notifier(config),
        notification_permission_probe=notification_permission_probe,
        notification_permission_grant=notification_permission_grant,
    )


def run_once(
    context: RunContext,
    *,
    budget_seconds: float | None = None,
    max_tasks: int | None = None,
    report: RunReport | None = None,
) -> RunReport:
    """Perform exactly one night and leave a report, whatever happens.

    ``budget_seconds`` and ``max_tasks`` default to the configuration. The
    returned report's :attr:`~aliexpress_coins.runner.report.RunReport.ok` is
    true for a completed or budget-ended run **unless** an allowed task was lost;
    a hygiene, route or report failure is a run-level failure. A walk that ends
    while an allowed task failed and is still claimable is not a success: it ends
    ``failed`` with a run failure whose detail names the task and its reason,
    even though every row that still looked dispatchable was consumed. A
    budget-ended walk that lost a task keeps ``budget_exhausted`` as its run
    failure code but is also reported ``failed`` with the task named. Every
    run-level failure is named by :mod:`aliexpress_coins.runner.failures` and
    recorded in ``run.json`` under ``failure``; a task that did not verify also
    carries its own code in the task row.
    """
    log = context.logger if context.logger is not None else LOG
    budget = context.config.budget_seconds if budget_seconds is None else budget_seconds
    task_budget = resolve_task_budget(context.config, context.catalogue, max_tasks=max_tasks)
    task_limit = task_budget.limit
    if budget <= 0:
        raise ValueError(f'budget_seconds must be positive, got {budget!r}')

    started = context.clock()
    report = (
        report
        if report is not None
        else RunReport.for_run(
            context.config.runs_dir,
            budget_seconds=budget,
            clock=context.wall_clock,
        )
    )
    controller = context.controller
    observer = context.observer
    roster: Roster | None = None
    final_roster: Roster | None = None
    day_refresh: DayRefreshResult | None = None
    day_refresh_blocked = False
    status = RunStatus.COMPLETED
    detail: str | None = None
    attempted: set[str] = set()
    reset_attempted: set[str] = set()
    blocked: set[str] = set()
    passes = 0
    attempts: dict[str, int] = {}
    failures: dict[str, int] = {}
    blacklist: dict[str, int] = {}
    task_started: float | None = None
    artifacts = ArtifactStore(report.runs_dir, report.run_id)
    recorder = FailureRecorder(
        report,
        clock=context.clock,
        sleep=context.sleep,
        wall_clock=context.wall_clock,
        logger=log,
    )
    record_dismissal = _popup_recorder(report)
    if context.record_round_grid is None:

        def record_round_grid(index: int, frame: Snapshot) -> None:
            _record_frame(report, artifacts, frame, f'surprise-items-round-{index}-grid', log)

        context.record_round_grid = record_round_grid
    if context.record_foreground_loss is None:
        loss_counts: dict[str, int] = {}

        def record_foreground_loss(key: str, frame: Snapshot) -> None:
            count = loss_counts.get(key, 0) + 1
            loss_counts[key] = count
            name = f'browse-{key}-foreground-lost' if count == 1 else f'browse-{key}-foreground-lost-{count}'
            _record_frame(report, artifacts, frame, name, log)

        context.record_foreground_loss = record_foreground_loss
    event_log = RunEventLog(report.event_log_path)
    raw_capture = unwrap_capture(context.capture)
    log.addHandler(event_log)
    try:
        event_log.record(
            {'event': 'run_started', 'run_id': report.run_id, 'started_at': report.started_at.isoformat()},
        )
    except Exception as exc:
        log.warning('%s', _event('run_log_failed', detail=f'{type(exc).__name__}: {exc}'))

    widget_link_attempted = False

    def fire_widget_link_once(route: SurfaceRoute | None = None) -> None:
        """Fire the additive widget visit after the first shortcut, once a run.

        The flag lives for the whole ``run_once`` call, so refresh re-entries,
        recovery resets, surface restarts and retries cannot fire it again. A
        dry run calls it without a route because it may already be on the coin
        page. Any failure is logged and leaves the run on the shortcut route
        (#205).
        """
        nonlocal widget_link_attempted
        if widget_link_attempted or (route is not None and route is not SurfaceRoute.SHORTCUT):
            return
        widget_link_attempted = True
        fire = context.fire_widget_link
        if fire is None:
            return
        try:
            link = fire()
        except RunInterrupted:
            raise
        except Exception as exc:
            detail = f'{type(exc).__name__}: {exc}'
            report.widget_link = {'fired': False, 'landed': False, 'detail': detail}
            log.warning('%s', _event('widget_link_failed', detail=detail))
            return
        report.widget_link = link.as_dict()
        log.log(
            logging.INFO if link.landed else logging.WARNING,
            '%s',
            _event('widget_link_fired', **link.as_dict()),
        )
        if not link.landed:
            log.warning('%s', _event('widget_link_fallback', detail=link.detail))
            context.navigate(SurfaceRoute.SHORTCUT)

    safety = context.safety if context.safety is not None else SafetyGuard(catalogue=context.catalogue)
    context.safety = safety
    context.capture = safety.wrap(recorder.wrap(raw_capture))

    def attach_action_hook(current: object) -> None:
        setter = getattr(current, 'set_action_hook', None)
        if callable(setter):
            setter(recorder.pin_action)

    if context.controller is not None:
        attach_action_hook(context.controller)
    if context.controller_factory is not None:
        factory = context.controller_factory

        def controller_factory(frame: Snapshot) -> Controller:
            created = factory(frame)
            attach_action_hook(created)
            return created

        context.controller_factory = controller_factory
    gate = context.gate if context.gate is not None else DispatchGate(context.catalogue, logger=log)
    context.gate = gate

    try:
        report.write()
        _warn_pass_ceiling(context.config, context.catalogue, log)
        _warn_task_ceiling(task_budget, log)
        hygiene = _retry_stage(context, 'hygiene', context.hygiene.prepare)
        report.hygiene = hygiene.as_dict()
        frame = _capture(context.capture)
        _guard_signed_in(context, frame)
        if context.config.dry_run:
            _plan_dry_run(
                context,
                report,
                frame,
                gate,
                log,
                task_budget=task_budget,
                budget_seconds=budget,
                fire_widget_link=fire_widget_link_once if context.fire_widget_link is not None else None,
            )
            status = report.status
            detail = report.detail or 'dry run planned no tasks'
        else:
            report.geometry = _geometry(frame)
            log.info('%s', _event('run_hygiene', **hygiene.as_dict()))

            controller = controller if controller is not None else _controller(context, frame)
            start_frame = frame
            if context.start_normalisation:
                frame = _normalise_start(
                    context,
                    controller,
                    report,
                    frame,
                    log,
                    on_dismiss=record_dismissal,
                )
            if context.state.first_run_of_day() and (
                not context.start_normalisation or is_known_good_coins_page(start_frame)
            ):
                # A stale coins page is still a coins page, so #168's surface
                # normalisation cannot see it. Re-enter through the measured
                # reload route and demand evidence before the first roster read,
                # once per local day (#178).
                frame, day_refresh = _refresh_day_boundary(
                    context,
                    controller,
                    report,
                    frame,
                    log,
                    trigger='first_run_of_day',
                    on_dismiss=record_dismissal,
                )
            _record_balance_before(
                context,
                controller,
                report,
                artifacts,
                frame,
                log,
                record_dismissal,
            )
            roster, route_error = _discover_or_fallback(
                context,
                controller,
                on_dismiss=record_dismissal,
                after_first_navigation=fire_widget_link_once,
            )
            roster = _with_settled_families(roster, context.state, context.catalogue)
            if _empty_day_contradiction(roster, context.state, context.catalogue):
                contradiction_frame = _capture(context.capture)
                _, contradiction = _refresh_day_boundary(
                    context,
                    controller,
                    report,
                    contradiction_frame,
                    log,
                    trigger='empty_day_contradiction',
                    on_dismiss=record_dismissal,
                )
                reread, route_error2 = _discover_or_fallback(
                    context,
                    controller,
                    on_dismiss=record_dismissal,
                    after_first_navigation=fire_widget_link_once,
                )
                reread = _with_settled_families(reread, context.state, context.catalogue)
                if day_refresh is None or (contradiction.proved and not day_refresh.proved):
                    day_refresh = contradiction
                roster = reread
                route_error = route_error2 or route_error
                if _empty_day_contradiction(roster, context.state, context.catalogue) and not contradiction.proved:
                    day_refresh_blocked = True
                    log.warning(
                        '%s',
                        _event(
                            'day_refresh_blocked',
                            detail=(
                                'the first pass read no dispatchable row while the catalogue still had '
                                'claimable families and the day state was empty; the forced reload and '
                                'second read could not prove a fresh frame, so the stale all-claimed '
                                "surface was not accepted as today's roster"
                            ),
                        ),
                    )
            if day_refresh is not None and not day_refresh.proved:
                day_refresh_blocked = True
            roster = _with_day_refresh(roster, day_refresh, blocked=day_refresh_blocked)
            report.route_error = route_error
            if roster.empty and roster.surface_variant is Surface.UNKNOWN:
                # An empty roster is a load fault when the signed-out screen is
                # underneath it. Detect the account once and stop the whole night:
                # no task can be collected until a human signs in.
                _guard_signed_in(context, _capture(context.capture))
            report.roster = roster.as_dict()
            _record_roster_diagnostics(roster, log)
            _record_unrecognised_tasks(report, artifacts, roster, log)
            _record_unbound_evidence(report, artifacts, roster, log)
            report.surface = roster.surface_variant.value if roster.surface_variant is not None else None
            gate.surface = report.surface
            report.write()
            if roster.empty and roster.surface_variant is Surface.NON_APP:
                raise StateTimeout('the shortcut route did not leave the non-app foreground surface')
            if day_refresh_blocked:
                reason = (
                    day_refresh.detail
                    if day_refresh is not None and not day_refresh.proved
                    else 'the forced reload after the zero-dispatch contradiction did not prove a fresh frame'
                )
                raise StateTimeout(f'{reason}; the unproved frame was not used for dispatch')
            context.state.begin_run(at=context.wall_clock())
            reconciled: set[str] = set()
            live_action_keys: set[str] = set()
            withdrawn_keys: set[str] = set()
            coverage_sample_limit = _coverage_sample_limit(
                claimable_families=_coverage_family_count(context.catalogue),
            )
            observer = (
                observer
                if observer is not None
                else _observer(
                    context,
                    report,
                    roster,
                    max_observations=task_limit + coverage_sample_limit + 2,
                )
            )
            family_store = context.family_store or FamilyObservationStore.from_state(
                context.state,
                clock=lambda: context.wall_clock().astimezone(context.config.timezone),
                logger=log,
            )
            union_roster: Roster | None = roster
            coverage = _CoverageTracker(sample_limit=coverage_sample_limit)
            coverage.record(roster, roster)
            last_observation: RosterObservation | None = None

            def reconcile_pass(candidate: Roster | None, *, sample: int | None = None) -> None:
                """Reconcile one sample, keeping live actions ahead of claims."""
                live_action_keys.update(_live_action_keys(candidate))
                settlements_before = {key for key in live_action_keys if context.state.is_sheet_settlement(key)}
                reconciled.update(
                    _reconcile_claimed_families(
                        candidate,
                        context.state,
                        context.catalogue,
                        log,
                        live_keys=live_action_keys,
                        sample=sample,
                    ),
                )
                withdrawn_keys.update(key for key in settlements_before if not context.state.is_sheet_settlement(key))
                withdrawn_keys.update(
                    _withdraw_refuted_settlements(
                        reconciled,
                        live_action_keys,
                        context.state,
                        log,
                        sample=sample,
                    ),
                )

            reconcile_pass(roster)

            def absorb(observation: RosterObservation | None) -> bool:
                """Fold one readable observation into the night's union of rows."""
                nonlocal union_roster, last_observation
                last_observation = observation
                if observation is None or observation.roster is None or observation.failed or observation.cap_reached:
                    coverage.record_failure()
                    return False
                _record_unrecognised_tasks(report, artifacts, observation.roster, log)
                _record_unbound_evidence(report, artifacts, observation.roster, log)
                reconcile_pass(observation.roster, sample=observation.sequence)
                union_roster = merge_rosters(union_roster, observation.roster)
                coverage.record(observation.roster, union_roster)
                return True

            absorb(
                _observe(
                    context,
                    controller,
                    observer,
                    route=roster.route,
                    on_dismiss=record_dismissal,
                ),
            )
            _record_policy_skips(report, roster, logger=log, gate=gate)
            report.observations = observer.sequence
            report.write()

            probe_day = context.wall_clock().astimezone(context.config.timezone).date()
            probe_due = _due_probe_keys(family_store, context.catalogue, probe_day, log)
            probed: set[str] = set()
            if probe_due:
                # A dormant family is due one explicit extra sample on the
                # slower cadence. Take it before selection so a row that is back
                # can be dispatched by this same run.
                if absorb(
                    _restart_surface(
                        context,
                        controller,
                        observer,
                        report,
                        on_dismiss=record_dismissal,
                        reason=(
                            'dormant family probe due: take one extra sample for '
                            + ', '.join(repr(key) for key in probe_due)
                        ),
                    ),
                ):
                    probed.update(probe_due)
                else:
                    log.warning(
                        '%s',
                        _event(
                            'family_probe_failed',
                            families=list(probe_due),
                            detail='the extra probe sample was not readable; its cadence does not advance',
                        ),
                    )
                _record_policy_skips(
                    report,
                    observer.roster or roster,
                    logger=log,
                    gate=gate,
                )
                report.observations = observer.sequence
                report.write()

            max_passes = context.config.max_passes
            max_attempts = context.config.max_task_attempts
            report.max_passes = max_passes
            report.max_task_attempts = max_attempts
            blacklist = dict(context.state.snapshot().blacklist)
            report.blacklist = dict(blacklist)
            attempted_this_pass: set[str] = set()
            settled: set[str] = set()
            passes = 1
            report.passes = passes
            dispatched_this_pass = False
            no_progress_passes = 0
            pass_start_dispatchable = _dispatchable_identities(
                union_roster if union_roster is not None else roster,
                context.state,
                blocked=blocked,
                blacklisted=blacklist,
                settled=settled,
            )

            while True:
                if context.stop.is_set():
                    status = RunStatus.STOPPED
                    detail = 'stop requested between tasks'
                    break
                elapsed = max(0.0, context.clock() - started)
                if elapsed >= budget:
                    status = RunStatus.BUDGET
                    detail = f'wall-clock budget of {budget:g}s exhausted'
                    report.record_failure(failure(FailureCode.BUDGET_EXHAUSTED, detail=detail))
                    break
                if sum(attempts.values()) >= task_limit:
                    status = RunStatus.BUDGET
                    detail = task_budget.describe_stop()
                    report.record_failure(failure(FailureCode.BUDGET_EXHAUSTED, detail=detail))
                    break

                latest = observer.roster if observer.roster is not None else roster
                if latest is None:  # pragma: no cover - set immediately above
                    break
                union_roster = merge_rosters(union_roster, latest)
                current = union_roster
                current_dispatchable = _dispatchable_identities(
                    current,
                    context.state,
                    blocked=blocked,
                    blacklisted=blacklist,
                    settled=settled,
                )
                progressed = _pass_progressed(
                    dispatched_this_pass,
                    current_dispatchable,
                    pass_start_dispatchable,
                )
                if not current_dispatchable:
                    unbound_detail = _unbound_parse_detail(
                        current,
                        context.state,
                        settled=settled,
                        blocked=blocked,
                        blacklisted=blacklist,
                    )
                    if unbound_detail is not None:
                        _record_unbound_evidence(report, artifacts, current, log)
                        status = RunStatus.FAILED
                        detail = unbound_detail
                        report.record_failure(failure(FailureCode.ACTION_UNBOUND, detail=unbound_detail))
                        break
                # Keep the latest sample's entries and unreadable count so a
                # titleless partial render still restarts (#137); use the
                # reconciled union for card failures so a stale bare title
                # cannot reopen a night another sample read.
                restart_roster = replace(
                    latest,
                    card_structure_failures=current.card_structure_failures,
                    card_structure_titles=current.card_structure_titles,
                    card_structure_keys=current.card_structure_keys,
                )
                surface_reason = _pass_restart_reason(restart_roster, last_observation)
                if surface_reason is not None:
                    bound, no_progress_passes = _next_pass_bound(
                        passes=passes,
                        max_passes=max_passes,
                        no_progress_passes=no_progress_passes,
                        progressed=progressed,
                    )
                    if bound is not None:
                        status = RunStatus.BUDGET
                        detail = f'{bound}; {surface_reason}'
                        report.record_failure(failure(FailureCode.BUDGET_EXHAUSTED, detail=detail))
                        break
                    passes += 1
                    report.passes = passes
                    attempted_this_pass.clear()
                    dispatched_this_pass = False
                    pass_start_dispatchable = current_dispatchable
                    absorb(
                        _restart_surface(
                            context,
                            controller,
                            observer,
                            report,
                            on_dismiss=record_dismissal,
                            reason=surface_reason,
                        ),
                    )
                    _record_policy_skips(
                        report,
                        observer.roster or current,
                        logger=log,
                        gate=gate,
                    )
                    report.observations = observer.sequence
                    report.write()
                    continue

                entry = _next_entry(
                    current,
                    context.state,
                    blocked,
                    blacklisted=blacklist,
                    attempted=attempted_this_pass,
                    settled=settled,
                )
                if entry is None:
                    pending = _next_entry(
                        current,
                        context.state,
                        blocked,
                        blacklisted=blacklist,
                        settled=settled,
                    )
                    restart_reason = _stuck_row_reason(
                        current,
                        context.state,
                        settled=settled,
                        blocked=blocked,
                        blacklisted=blacklist,
                    )
                    if pending is None and restart_reason is None:
                        required = _claimable_coverage_keys(
                            context.catalogue,
                            context.state,
                            blacklist,
                            family_store,
                            log,
                            roster=current,
                            complete_enumeration=coverage.enumerated(),
                        )
                        if current.incomplete:
                            # The read already proves the night is open. Another
                            # sample cannot turn an incomplete roster into proof.
                            coverage.stop_reason = 'incomplete_roster'
                            detail = 'no dispatchable row remains'
                            break
                        if coverage.wants_sample(required):
                            # A finished pass is one sample of a rotating sheet.
                            # Sample until the union covers every claimable family,
                            # or until an explicit bound proves no new family is
                            # appearing. Whole-sample agreement is not the test.
                            absorb(
                                _restart_surface(
                                    context,
                                    controller,
                                    observer,
                                    report,
                                    on_dismiss=record_dismissal,
                                    reason=coverage.sample_reason(required, current),
                                ),
                            )
                            _record_policy_skips(
                                report,
                                observer.roster or current,
                                logger=log,
                                gate=gate,
                            )
                            report.observations = observer.sequence
                            report.write()
                            continue
                        coverage.finish(required)
                        if coverage.reached(required):
                            detail = 'no dispatchable row remains'
                        else:
                            detail = f'no dispatchable row remains; {coverage.stop_detail(required)}'
                        break
                    bound, no_progress_passes = _next_pass_bound(
                        passes=passes,
                        max_passes=max_passes,
                        no_progress_passes=no_progress_passes,
                        progressed=progressed,
                    )
                    if bound is not None:
                        status = RunStatus.BUDGET
                        detail = bound
                        if pending is not None:
                            detail = f'{detail}; {_identity(pending)!r} is still dispatchable'
                        elif restart_reason is not None:
                            detail = f'{detail}; {restart_reason}'
                        report.record_failure(failure(FailureCode.BUDGET_EXHAUSTED, detail=detail))
                        break
                    passes += 1
                    report.passes = passes
                    attempted_this_pass.clear()
                    dispatched_this_pass = False
                    pass_start_dispatchable = current_dispatchable
                    if restart_reason is not None:
                        absorb(
                            _restart_surface(
                                context,
                                controller,
                                observer,
                                report,
                                on_dismiss=record_dismissal,
                                reason=restart_reason,
                            ),
                        )
                        _record_policy_skips(
                            report,
                            observer.roster or current,
                            logger=log,
                            gate=gate,
                        )
                        report.observations = observer.sequence
                    report.write()
                    continue

                spec = entry.spec
                if spec is None:  # pragma: no cover - _next_entry only returns allowed rows
                    continue
                identity = _identity(entry)
                attempts_before = attempts.get(identity, 0)
                task_started = context.clock()
                task_index = report.begin_task(
                    title=entry.title,
                    key=spec.key,
                    category=spec.category.value,
                )
                report.write()

                def note_attempt(_identity: str = identity) -> None:
                    attempts[_identity] = attempts.get(_identity, 0) + 1

                retry_record: RecoveryRecord | None = None
                retry_dispatches = 0
                settled_after_reset = False
                try:
                    with _task_budget(context, started + budget):
                        result = _dispatch_with_retry(
                            context,
                            controller,
                            entry,
                            on_attempt=note_attempt,
                            recorder=recorder,
                        )
                        trigger = _reset_retry_trigger(result) if context.task_recovery else None
                        if (
                            trigger is not None
                            and identity not in reset_attempted
                            and failures.get(identity, 0) + 1 < max_attempts
                            and sum(attempts.values()) < task_limit
                        ):
                            reset_attempted.add(identity)
                            retried, retry_record, settled_after_reset = _reset_retry_task(
                                context,
                                controller,
                                observer,
                                report,
                                entry,
                                result,
                                trigger=trigger,
                                on_attempt=note_attempt,
                                recorder=recorder,
                                on_dismiss=record_dismissal,
                            )
                            if retried is not None:
                                retry_dispatches = 1
                                result = retried
                except RunBudgetExceeded as exc:
                    # The task may have tapped before it was cut off, so a later
                    # run must re-check the fresh row instead of dispatching it
                    # blind. Mark conservatively; an unacted row simply re-checks.
                    _mark_acted_unverified(context, spec.key)
                    detail = f'wall-clock budget of {budget:g}s exhausted during {entry.title!r}'
                    report.abort_in_flight(
                        code=RunStatus.BUDGET.value,
                        reason=str(exc),
                        failure=failure(FailureCode.BUDGET_EXHAUSTED, detail=detail),
                        duration_seconds=_task_duration(context, task_started),
                    )
                    task_started = None
                    status = RunStatus.BUDGET
                    # The aborted task row is the record of this dispatch; do
                    # not also list the same row as a never-run budget skip.
                    blocked.add(identity)
                    report.record_failure(failure(FailureCode.BUDGET_EXHAUSTED, detail=detail))
                    report.write()
                    break
                made = attempts.get(identity, 0) - attempts_before
                if _page_did_not_load(result):
                    # The app never opened the destination, so this dispatch is
                    # not evidence about the family. Refund the attempt the
                    # dispatch seam reserved; the row is still blocked in this
                    # run (below) but is neither blacklisted nor billed (#202).
                    if attempts_before:
                        attempts[identity] = attempts_before
                    else:
                        attempts.pop(identity, None)
                    made = 0
                if made > 0:
                    # A real attempt — completed, failed or a stale-row skip —
                    # is the progress that earns another sweep (#141).
                    dispatched_this_pass = True
                duration = max(0.0, context.clock() - task_started)
                attempted.add(identity)
                attempted_this_pass.add(identity)
                if retry_record is not None:
                    result = replace(
                        result,
                        payload={**result.payload, 'recovery': retry_record.as_dict()},
                    )
                _record_dismissals(report, result.as_dict())
                if result.completed and result.verification == 'row_claimed':
                    # The same family was proved done by its claimed row on the
                    # sheet. Name that device evidence in the night report, and
                    # keep it as a reconciled family even though the completion
                    # was written by the attempt that earned it.
                    reconciled.add(spec.key)
                    count = _daily_count(context.state, spec.key)
                    log.info(
                        '%s',
                        _event(
                            'family_reconciled_from_sheet',
                            key=spec.key,
                            title=entry.title,
                            reconciled_count=count,
                            daily_limit=spec.max_per_run,
                            evidence=result.detail,
                        ),
                    )
                report.finish_task(
                    task_index,
                    outcome=result.outcome,
                    verification=result.verification,
                    detail=result.detail,
                    duration_seconds=duration,
                    completed=result.completed,
                    result=result.as_dict(),
                    failure=result.failure,
                )
                task_started = None
                log.log(
                    task_log_level(result.outcome),
                    '%s',
                    _event(
                        'task_outcome',
                        key=spec.key,
                        title=entry.title,
                        outcome=result.outcome,
                        verification=result.verification,
                        completed=result.completed,
                        code=None if result.failure is None else result.failure.code.value,
                        seconds=round(duration, 3),
                        attempt=attempts.get(identity, 0),
                        pass_number=passes,
                    ),
                )
                if result.completed or made > 0:
                    # Re-enumerate after every real attempt, including a failure
                    # and a row that vanished between enumeration and dispatch.
                    # A no-tap refusal/re-check did not change the surface.
                    absorb(
                        _observe(
                            context,
                            controller,
                            observer,
                            route=None,
                            on_dismiss=record_dismissal,
                        ),
                    )
                    _record_policy_skips(report, observer.roster or current, logger=log, gate=gate)
                    report.observations = observer.sequence

                if result.completed:
                    # Completion is per-pass: a repeatable row below its daily
                    # limit is offered again on the next sweep. The daily limit
                    # itself is still state.count() in _next_entry. A success
                    # resets the failure streak; it is not an attempt against
                    # the blacklist bound.
                    failures.pop(identity, None)
                    blacklist.pop(identity, None)
                elif settled_after_reset:
                    # The fresh post-reset read showed the row claimed or
                    # without its action. Never re-press it from a stale roster
                    # in a later pass (#137/#168).
                    settled.add(identity)
                elif made == 0:
                    # Nothing was tapped and no attempt was spent. Keep the
                    # #93 safety rule and do not spin the same refusal in a
                    # later pass; the row's failure remains in the report.
                    blocked.add(identity)
                elif _needs_another_pass(result):
                    # The reset retry is a real dispatch against the same
                    # per-task failure budget, so a retry that did not complete
                    # spends the second failure slot (#168).
                    failed = failures.get(identity, 0) + 1 + retry_dispatches
                    failures[identity] = failed
                    if result.verification in _NON_RETRYABLE_VERIFICATIONS:
                        # A reset cannot manufacture an absent control or a
                        # refusal. Record the failure once and stop dispatching
                        # this row rather than retry it into a loop (#168).
                        blocked.add(identity)
                    elif result.acted:
                        # #93: an action whose effect is unknown is never repeated
                        # inside the same run. The next day re-checks the fresh row.
                        blocked.add(identity)
                    elif failed >= max_attempts:
                        blacklist = _blacklist_task(
                            report,
                            context.state,
                            entry,
                            attempts=failed,
                            blacklist=blacklist,
                            logger=log,
                        )
                    else:
                        named = result.failure
                        if named is not None and named.retryable:
                            delay = retry_delay(failed - 1)
                            log.warning(
                                '%s',
                                _event(
                                    'failure_retry',
                                    code=named.code.value,
                                    scope=named.retry.value,
                                    stage='task',
                                    key=spec.key,
                                    attempt=failed,
                                    delay_seconds=delay,
                                ),
                            )
                            context.sleep(delay)
                    # Otherwise the row stays pending for the next pass.
                else:
                    settled.add(identity)
                report.write()

            report.passes = passes
            report.attempts = dict(attempts)
            report.blacklist = dict(blacklist)
            latest_roster = observer.roster if observer is not None and observer.roster is not None else roster
            final_roster = merge_rosters(union_roster, latest_roster) if latest_roster is not None else union_roster
            if final_roster is not None:
                final_roster = _with_day_refresh(final_roster, day_refresh, blocked=day_refresh_blocked)
                reconcile_pass(
                    final_roster,
                    sample=last_observation.sequence if last_observation is not None else None,
                )
                final_roster = _with_settled_families(final_roster, context.state, context.catalogue)
                # The latest readable sheet decides what is offered and what was
                # withdrawn; the union is only the dispatch candidate set. Using
                # the union here would keep a row that a later complete sheet
                # already omitted, and report it as an unclaimed failure (#181).
                classification_roster = latest_roster if latest_roster is not None else final_roster
                complete_enumeration = coverage.enumerated() and not final_roster.incomplete
                required = _claimable_coverage_keys(
                    context.catalogue,
                    context.state,
                    blacklist,
                    family_store,
                    log,
                    roster=classification_roster,
                    complete_enumeration=complete_enumeration,
                )
                if coverage.stop_reason in {'not_started', 'run_ended'}:
                    coverage.finish(required)
                stable = coverage.samples >= MIN_COVERAGE_SAMPLES and coverage.stable_samples >= COVERAGE_STALE_SAMPLES
                read_trustworthy = coverage.assessed(required) and not final_roster.incomplete
                no_more_rounds = _no_more_rounds_keys(
                    classification_roster,
                    context.catalogue,
                    context.state,
                    blacklist,
                    complete_enumeration=complete_enumeration,
                )
                offered_unclaimed = _offered_unclaimed_keys(
                    classification_roster,
                    context.catalogue,
                    context.state,
                    blacklist,
                    live_keys=live_action_keys.difference(no_more_rounds),
                )
                unread_families, already_claimed_families, not_offered, dormant = _family_rotation(
                    final_roster,
                    context.catalogue,
                    context.state,
                    blacklist,
                    family_store,
                    day=context.wall_clock().astimezone(context.config.timezone).date(),
                    samples=coverage.samples,
                    dormancy_days=context.config.family_dormancy_days,
                    retry_days=context.config.family_retry_days,
                    probed=probed,
                    trustworthy=read_trustworthy,
                    no_more_rounds=no_more_rounds,
                    live_action_keys=live_action_keys,
                    logger=log,
                )
                final_roster = replace(
                    final_roster,
                    rotation_samples=coverage.samples,
                    rotation_agreeing_samples=coverage.stable_samples,
                    rotation_stable_samples=coverage.stable_samples,
                    rotation_union_sizes=tuple(coverage.union_sizes),
                    rotation_growth=tuple(coverage.growth),
                    rotation_first_seen=tuple(sorted(coverage.first_seen.items(), key=lambda item: (item[1], item[0]))),
                    rotation_sample_families=tuple(coverage.sample_families),
                    rotation_stop_reason=coverage.stop_reason,
                    rotation_growing_at_bound=coverage.bound_hit_mid_growth(required),
                    rotation_sample_bound=coverage.sample_limit,
                    rotation_stable=stable,
                    # Coverage is the completion proof, but a claimable family
                    # absent from a stable union is still a third state (#165):
                    # more sampling was wanted, so the night stays open.
                    rotation_confirmed=read_trustworthy and not unread_families,
                    unread_families=unread_families,
                    no_more_rounds_families=no_more_rounds,
                    offered_unclaimed_families=offered_unclaimed,
                    not_offered_families=not_offered,
                    dormant_families=dormant,
                    already_claimed_families=already_claimed_families,
                    reconciled_families=tuple(sorted(reconciled)),
                    withdrawn_families=tuple(sorted(withdrawn_keys)),
                )
            _record_unrun(
                report,
                final_roster,
                context.state,
                attempted,
                status=status,
                detail=detail,
                logger=log,
                blacklisted=blacklist,
                blocked=blocked,
                settled=settled,
            )
            if observer is not None:
                report.observations = observer.sequence
            if final_roster is not None:
                report.roster = final_roster.as_dict()
                _record_roster_diagnostics(final_roster, log)
                _record_unrecognised_tasks(report, artifacts, final_roster, log)
                _record_unbound_evidence(report, artifacts, final_roster, log)
                report.surface = (
                    final_roster.surface_variant.value if final_roster.surface_variant is not None else report.surface
                )
    except RunAborted as exc:
        status = RunStatus.ABORTED
        if context.safety is not None:
            context.safety.disarm()
        report.abort = exc.as_dict()
        report.record_failure(exc.failure)
        detail = exc.failure.describe()
        report.abort_in_flight(
            code=exc.code.value,
            reason=exc.reason,
            failure=exc.failure,
            screen=exc.screen.as_dict(),
            duration_seconds=_task_duration(context, task_started),
        )
        _record_abort_frame(context, report, artifacts, log, abort=exc)
        log.error('%s', _event('run_aborted', code=exc.code.value, detail=detail))
    except RunInterrupted as exc:
        status = RunStatus.STOPPED
        detail = f'stop requested: {exc}'
        report.abort_in_flight(
            code=RunStatus.STOPPED.value,
            reason=detail,
            duration_seconds=_task_duration(context, task_started),
        )
        log.warning('%s', _event('run_stopped', detail=detail))
    except Exception as exc:
        status = RunStatus.FAILED
        named = classify_exception(exc, default=FailureCode.INTERNAL_ERROR)
        if named is None:  # pragma: no cover - RunInterrupted is handled above
            raise
        report.record_failure(named)
        detail = named.describe()
        report.error = f'{type(exc).__name__}: {exc}'
        report.abort_in_flight(
            code=named.code.value,
            reason=detail,
            failure=named,
            duration_seconds=_task_duration(context, task_started),
        )
        log.exception('%s', _event('run_failed', detail=detail))
    finally:
        try:
            if (
                controller is not None
                and not context.config.dry_run
                and report.failure_code != FailureCode.APP_LOGGED_OUT.value
            ):
                _finish_on_coins_page(
                    context,
                    controller,
                    report,
                    artifacts,
                    log,
                    on_dismiss=record_dismissal,
                )
            if status is RunStatus.FAILED:
                # A dry run has already ended; use the unwrapped source so the
                # diagnostic frame cannot trip the guard and overwrite the
                # planner's named failure.
                _record_failure_frame(
                    context,
                    report,
                    artifacts,
                    log,
                    capture=raw_capture if context.config.dry_run else None,
                )
        except RunAborted as exc:
            status = RunStatus.ABORTED
            if context.safety is not None:
                context.safety.disarm()
            report.abort = exc.as_dict()
            report.record_failure(exc.failure)
            detail = exc.failure.describe()
            report.abort_in_flight(
                code=exc.code.value,
                reason=exc.reason,
                failure=exc.failure,
                screen=exc.screen.as_dict(),
                duration_seconds=_task_duration(context, task_started),
            )
            _record_abort_frame(context, report, artifacts, log, abort=exc)
            log.error('%s', _event('run_aborted', code=exc.code.value, detail=detail))
        if status in (RunStatus.COMPLETED, RunStatus.BUDGET) and not context.config.dry_run:
            finished_walk = status is RunStatus.COMPLETED
            rotation_payload = cast(dict[str, Any], (report.roster or {}).get('rotation') or {})
            rotation_open = bool(
                report.roster
                and rotation_payload.get('confirmed') is False
                # An abrupt budget stop did not finish the sampling decision; it
                # is not a night record, exactly as before #165.
                and rotation_payload.get('stopping_reason') != 'run_ended'
                and not _roster_incomplete_without_rotation(report.roster),
            )
            incomplete = _incomplete_run_detail(report, context.state, context.catalogue)
            if incomplete is not None:
                # A finished walk is not a finished day. Every allowed row that
                # ended failed, or is still blacklisted, remains unclaimed work;
                # the run must not look like a clean night (#143). A budget stop
                # that already lost a task is not a clean budget stop either.
                if status is RunStatus.BUDGET:
                    detail = f'{detail}; {incomplete}' if detail else incomplete
                else:
                    detail = incomplete
                    report.record_failure(failure(FailureCode.TASK_UNVERIFIED, detail=incomplete))
                status = RunStatus.FAILED
            if finished_walk or incomplete is not None or rotation_open:
                night = _night_record(report, context.state, context.catalogue, roster=final_roster)
                try:
                    context.state.record_night(night)
                except Exception as exc:
                    # The report must not claim a day state the store never accepted.
                    log.warning('%s', _event('state_complete_failed', detail=f'{type(exc).__name__}: {exc}'))
                else:
                    report.night = night.as_dict()
                    log.log(
                        logging.INFO if night.complete else logging.WARNING,
                        '%s',
                        _event(
                            'night_decided',
                            outcome=night.outcome.value,
                            complete=night.complete,
                            dispatched=night.dispatched,
                            completed=night.completed,
                            retryable_failures=night.retryable_failures,
                        ),
                    )
        finalized = False
        try:
            report.passes = passes
            report.attempts = dict(attempts)
            report.blacklist = dict(blacklist)
            used = max(0.0, context.clock() - started)
            report.finish(status, detail=detail, budget_used_seconds=used, finished_at=context.wall_clock())
            report.write()
            finalized = True
            log.log(
                run_log_level(report.status),
                '%s',
                _event(
                    'run_finished',
                    run_id=report.run_id,
                    status=report.status.value,
                    failure_code=report.failure_code,
                    budget_used_seconds=round(report.budget_used_seconds, 3),
                    tasks=len(report.tasks),
                    skipped=len(report.skipped),
                ),
            )
        finally:
            # The report is final before cleanup touches adb. Restore comes
            # before delivery or retention so a slow webhook cannot outlive the
            # container's stop grace and leave rotation pinned.
            try:
                context.hygiene.restore()
            except Exception as exc:
                log.warning('%s', _event('hygiene_restore_failed', detail=f'{type(exc).__name__}: {exc}'))
            finally:
                try:
                    if finalized:
                        _notify(context, report, log)
                        _prune(context, report, log)
                finally:
                    log.removeHandler(event_log)
                    event_log.close()
    return report


def _plan_dry_run(
    context: RunContext,
    report: RunReport,
    frame: Snapshot,
    gate: DispatchGate,
    log: logging.Logger,
    *,
    task_budget: TaskBudget,
    budget_seconds: float,
    fire_widget_link: Callable[[], None] | None = None,
) -> None:
    """Plan the night from the settled visible surface without tapping.

    The route may be fired to reach the coins page (an ``am start``, not an
    in-app tap), then the same :func:`wait_for_coin_page` a live run uses must
    see the page stop loading before the roster is enumerated. A dry run also
    fires the additive widget visit once before its settled read (#205), either
    after the shortcut it takes or in place when it is already on a coin page.
    A recognized
    task surface with missing rows also waits for frame stability and performs
    a bounded re-read of the actual row set. Those are the #19 primitives behind
    #76/#120: classifying a partial render once and calling the resulting zero
    a plan is the "absence is not evidence" failure in the planning path.

    The #38 route budget still applies: a readable surface with no usable rows
    gets the same warm re-entry a live run gets, which is what resets the
    documented empty-``Coins boost`` load fault. Every row goes through the same
    :class:`DispatchGate`; allowed rows that have an executor, an action and
    daily budget left become ordered steps, and refusals carry the gate's code,
    rule and reason. No executor runs and the controller is never asked for a
    tap.

    A surface that never becomes readable is not a clean zero. It is reported
    as a ``navigation_failed`` dry run with ``surface_unknown`` in the detail,
    so the CLI exits non-zero instead of telling the operator the day is empty.
    """
    max_tasks = task_budget.limit
    surface = classify_surface(frame)
    initial_state = classify(frame).state
    routes: list[SurfaceRoute] = []
    waits: list[CoinPageWait] = []
    stable_waits: list[dict[str, object]] = []
    content_waits: list[dict[str, object]] = []
    roster_waits: list[dict[str, object]] = []
    settle_note: str | None = None

    def fire_route() -> bool:
        nonlocal settle_note
        try:
            context.navigate(SurfaceRoute.SHORTCUT)
        except RunAborted, RunInterrupted:
            raise
        except Exception as exc:
            settle_note = f'could not read the coins page: {type(exc).__name__}: {exc}'
            report.plan_note = settle_note
            return False
        routes.append(SurfaceRoute.SHORTCUT)
        if fire_widget_link is not None:
            fire_widget_link()
        return True

    def settle(*, await_page: bool) -> None:
        nonlocal frame, surface
        if await_page:
            arrival = wait_for_coin_page(
                context.capture,
                timeout=DEFAULT_BOOST_TIMEOUT,
                interval=DEFAULT_BOOST_INTERVAL,
                clock=context.clock,
                sleep=context.sleep,
            )
            waits.append(arrival)
            frame = arrival.snapshot
            surface = classify_surface(frame)
            if arrival.classification.state is ScreenState.POPUP or not arrival.settled:
                # A cover or a still-loading frame is not a readable page. Do not
                # spend the row wait on it; the scheduler below names it.
                return
        if surface not in (
            Surface.ROWS_ABSENT,
            Surface.ROWS_PRESENT,
            Surface.INLINE_SUMMARY,
            Surface.BOOST_PAGE,
            Surface.EMPTY_BOOST,
        ):
            return
        if surface is Surface.EMPTY_BOOST:
            # The empty sentence is already the named load fault. It classifies
            # as ERROR, so polling it through the safety guard would turn a
            # probe failure into an unexpected-screen abort before it is named.
            return

        # A page marker can arrive before its rows. Frame stability is the
        # evidence that rendering stopped; elapsed time alone is not (#120).
        stable = wait_until_stable(
            context.capture,
            initial=frame,
            clock=context.clock,
            sleep=context.sleep,
        )
        stable_waits.append(stable.as_dict())
        frame = stable.frame
        surface = classify_surface(frame)
        if classify(frame).state is ScreenState.POPUP:
            return
        if surface in (Surface.ROWS_ABSENT, Surface.ROWS_PRESENT, Surface.INLINE_SUMMARY, Surface.BOOST_PAGE):
            # Re-read the actual row set after settling. has_task_rows() also
            # accepts a bare title, which is exactly the partial render that
            # used to become a confident surface_incomplete (#120).
            content = wait_for_text(
                context.capture,
                lambda candidate: _row_wait_target(candidate, context.catalogue),
                timeout=DEFAULT_BOOST_TIMEOUT,
                interval=DEFAULT_BOOST_INTERVAL,
                initial=frame,
                clock=context.clock,
                sleep=context.sleep,
            )
            content_waits.append(content.as_dict())
            frame = content.frame
            surface = classify_surface(frame)

    def read_roster(*, scroll: bool = True) -> Roster:
        controller = context.controller
        if controller is None and context.controller_factory is not None:
            controller = _controller(context, frame)
        if controller is not None and scroll and surface is Surface.BOOST_PAGE and context.scroll_rosters:
            roster = collect_roster(
                controller,
                context.capture,
                context.catalogue,
                frame,
                route=DiscoveryRoute.INLINE,
                settle=context.config.settle_seconds,
                sleep=context.sleep,
            )
        else:
            roster = enumerate_roster(frame, context.catalogue, route=DiscoveryRoute.INLINE)
        return replace(
            roster,
            surface_variant=surface,
            routes_taken=tuple(routes),
        )

    def confirm_roster(current: Roster) -> Roster:
        """Read until two fresh captures agree on the non-empty row set.

        A list can paint row 1 before row 2. One enumerable row is not proof
        that the roster finished rendering, so compare the actual titles,
        actions and badges before planning. A popup or error frame ends the
        wait immediately and is named by the scheduler below instead of being
        polled until the safety guard aborts.
        """
        nonlocal frame, surface
        previous: tuple[tuple[str, str | None, tuple[int, int] | None, str | None], ...] | None = None
        if current.empty:
            return current
        if current.scroll_count > 0:
            # Collection already merged every frame until the list stopped
            # revealing new titles. Re-reading one frame here would throw the
            # first screenful away and plan only the bottom of the list.
            return current

        def settled(candidate: Snapshot) -> Snapshot | None:
            nonlocal previous
            if classify(candidate).state in (ScreenState.POPUP, ScreenState.ERROR):
                return candidate
            candidate_roster = enumerate_roster(candidate, context.catalogue, route=DiscoveryRoute.INLINE)
            if candidate_roster.empty:
                previous = None
                return None
            signature = _roster_signature(candidate_roster)
            if signature == previous:
                return candidate
            previous = signature
            return None

        result = wait_for_text(
            context.capture,
            settled,
            timeout=DEFAULT_BOOST_TIMEOUT,
            interval=DEFAULT_BOOST_INTERVAL,
            clock=context.clock,
            sleep=context.sleep,
        )
        roster_waits.append(result.as_dict())
        frame = result.frame
        surface = classify_surface(frame)
        return read_roster()

    # The probe decides which route to take; the whole-list scroll happens once
    # on the settled surface below. Scrolling the probe would spend a gesture on
    # a page that may be replaced by the route or settle wait.
    initial_roster = read_roster(scroll=False)
    needs_route = (
        (surface is Surface.UNKNOWN and initial_roster.empty)
        or (surface is Surface.NON_APP and initial_roster.empty)
        or initial_state is ScreenState.POPUP
        or surface in (Surface.ROWS_ABSENT, Surface.EMPTY_BOOST)
    )
    if needs_route:
        if fire_route():
            # A popup may be cleared by the route, and an unclassified or empty
            # surface gets one shortcut attempt. A populated page is read as is.
            settle(await_page=True)
            roster = read_roster()
        else:
            roster = initial_roster
    elif surface in (Surface.ROWS_ABSENT, Surface.ROWS_PRESENT, Surface.INLINE_SUMMARY, Surface.BOOST_PAGE):
        # The probe can arrive directly on a boost page whose header and titles
        # rendered before its controls, or with only the first row painted.
        # Settle that page in place instead of reporting the first partial frame
        # or needlessly re-navigating. The widget visit is additive, so it is
        # fired here before the plan's first settled read (#205).
        if fire_widget_link is not None:
            fire_widget_link()
            settle(await_page=True)
        else:
            settle(await_page=False)
        roster = read_roster()
    else:
        if fire_widget_link is not None:
            fire_widget_link()
            settle(await_page=True)
            roster = read_roster()
        else:
            roster = initial_roster

    if surface in (Surface.ROWS_ABSENT, Surface.ROWS_PRESENT, Surface.INLINE_SUMMARY, Surface.BOOST_PAGE):
        roster = confirm_roster(roster)

    roster = _with_settled_families(roster, context.state, context.catalogue)
    frame_state = classify(frame).state
    unreadable = _unreadable_plan_reason(
        roster,
        surface,
        waits,
        stable_waits,
        content_waits,
        roster_waits,
        settle_note,
        initial_state,
        frame_state,
    )
    if unreadable is not None and frame_state is ScreenState.POPUP:
        # The classifier can see coin markers and rows through a modal; a
        # popup is not a readable coin page, so report it as unread rather
        # than planning the rows under the scrim. A non-popup unreadable
        # frame keeps any rows it did show as evidence.
        surface = Surface.UNKNOWN
        roster = Roster(
            entries=(),
            route=DiscoveryRoute.INLINE,
            catalogue_version=context.catalogue.version,
            default_deny_reason=context.catalogue.default_deny_reason,
            surface_variant=surface,
            routes_taken=tuple(routes),
        )

    report.geometry = _geometry(frame)
    report.roster = roster.as_dict()
    _record_roster_diagnostics(roster, log)
    report.surface = surface.value
    gate.surface = surface.value
    _record_unrecognised_tasks(
        report, ArtifactStore(report.runs_dir, report.run_id), roster, log, surface=surface.value
    )
    if _on_coin_page(frame):
        balance = read_coin_balance(frame)
        report.balance_before = balance
        report.balance_after = balance
        if balance is None:
            report.balance_note = 'the coins page did not render a readable balance for the dry-run baseline'

    steps: list[dict[str, object]] = []
    refusals: list[dict[str, object]] = []
    for entry in _ordered_entries(roster.entries):
        try:
            authorized = gate.authorize(entry)
        except PolicyRefused as exc:
            refusal = exc.refusal
            refusals.append(refusal.as_dict())
            _skip(
                report,
                log,
                title=entry.title,
                key=None,
                category=None,
                reason='policy',
                detail=f'{refusal.code}: {refusal.reason}',
            )
            continue

        spec = authorized.spec
        if spec is None:  # pragma: no cover - authorize only returns allowed rows
            continue
        if spec.category not in _EXECUTORS:
            _skip(
                report,
                log,
                title=authorized.title,
                key=spec.key,
                category=spec.category.value,
                reason='no executor',
                detail=f'{spec.category.value!r} has no executor in this issue',
            )
            continue
        if authorized.dispatch_target is None:
            _skip(
                report,
                log,
                title=authorized.title,
                key=spec.key,
                category=spec.category.value,
                reason='already claimed' if entry.claimed else 'no action',
                detail=(
                    'the row is already claimed on this sheet; no action is available'
                    if entry.claimed
                    else 'the row has no dispatchable action in this frame'
                ),
            )
            continue
        if context.state.count(spec.key) >= spec.max_per_run:
            _skip(
                report,
                log,
                title=authorized.title,
                key=spec.key,
                category=spec.category.value,
                reason='daily limit',
                detail=f'{spec.key!r} already reached its {spec.max_per_run} completion(s) today',
            )
            continue
        if len(steps) >= max_tasks:
            _skip(
                report,
                log,
                title=authorized.title,
                key=spec.key,
                category=spec.category.value,
                reason='run budget',
                detail=(
                    f'the task budget of {max_tasks} would stop the walk here; '
                    f"the catalogue's derived need is {task_budget.need} dispatch(es)"
                ),
            )
            continue
        steps.append(
            {
                'order': len(steps) + 1,
                'label': authorized.title,
                'key': spec.key,
                'category': spec.category.value,
                'rule': spec.key,
                'surface': surface.value,
            },
        )

    if unreadable is not None:
        report.status = RunStatus.FAILED
        report.detail = unreadable
        report.record_failure(failure(FailureCode.NAVIGATION_FAILED, detail=unreadable))
        plan_detail = f'dry-run probe failed: {unreadable}; no tap was issued'
    else:
        report.status = RunStatus.PLANNED
        report.detail = f'dry run: {len(steps)} task(s) planned, {len(refusals)} refusal(s); no tap was issued'
        plan_detail = report.detail

    rows_read = roster.count
    rows_allowed = len(roster.allowed_entries)
    rows_refused = len(roster.denied_entries)
    rows_dispatchable = len(roster.dispatchable_entries)
    rows_claimed = len(roster.claimed_entries)
    report.plan = {
        'dry_run': True,
        'probe_failed': unreadable is not None,
        'surface': surface.value,
        'max_tasks': max_tasks,
        'task_budget': task_budget.as_dict(),
        'budget_seconds': budget_seconds,
        'rows_read': rows_read,
        'rows_allowed': rows_allowed,
        'rows_refused': rows_refused,
        'rows_dispatchable': rows_dispatchable,
        'rows_claimed': rows_claimed,
        'steps': steps,
        'refusals': refusals,
        'taps_issued': 0,
        'waits': [wait.as_dict() for wait in waits],
        'stable_waits': stable_waits,
        'content_waits': content_waits,
        'roster_waits': roster_waits,
        'detail': plan_detail,
    }
    log.log(
        logging.ERROR if unreadable is not None else logging.INFO,
        '%s',
        _event(
            'dry_run_plan',
            surface=surface.value,
            rows_read=rows_read,
            rows_allowed=rows_allowed,
            rows_refused=rows_refused,
            rows_dispatchable=rows_dispatchable,
            rows_claimed=rows_claimed,
            steps=[step['label'] for step in steps],
            refusals=[refusal['label'] for refusal in refusals],
            taps_issued=0,
            probe_failed=unreadable is not None,
            unreadable=unreadable,
        ),
    )
    report.write()


def _has_plan_rows(snapshot: Snapshot, catalogue: TaskCatalogue) -> bool:
    """Whether ``snapshot`` contains an enumerable row, not just a rendered title."""
    if classify(snapshot).state is ScreenState.POPUP:
        return False
    return not enumerate_roster(snapshot, catalogue, route=DiscoveryRoute.INLINE).empty


def _row_wait_target(snapshot: Snapshot, catalogue: TaskCatalogue) -> Snapshot | None:
    """Return a frame that has rows or names a terminal surface.

    The row wait must stop on a popup or an error page as well as on rows. A
    false-only matcher would keep capturing the same dead screen until the
    safety guard aborted the run before the planner could name it.
    """
    if classify(snapshot).state in (ScreenState.POPUP, ScreenState.ERROR):
        return snapshot
    return snapshot if _has_plan_rows(snapshot, catalogue) else None


def _roster_signature(roster: Roster) -> tuple[tuple[str, str | None, tuple[int, int] | None, str | None], ...]:
    """The title/key/badge/action set that must stay unchanged before planning.

    Sorting makes this a content signature: a pure frame reorder is not a
    rendering change. The roster's own reading order is deliberately untouched.
    """
    rows = tuple(
        (
            entry.title,
            entry.key,
            (entry.progress.completed, entry.progress.total) if entry.progress is not None else None,
            entry.action.text if entry.action is not None else None,
        )
        for entry in roster.entries
    )
    return tuple(
        sorted(
            rows,
            key=lambda row: (row[0], row[1] or '', row[2] or (-1, -1), row[3] or ''),
        ),
    )


def _unreadable_plan_reason(
    roster: Roster,
    surface: Surface,
    waits: list[CoinPageWait],
    stable_waits: list[dict[str, object]],
    content_waits: list[dict[str, object]],
    roster_waits: list[dict[str, object]],
    settle_note: str | None,
    initial_state: ScreenState,
    frame_state: ScreenState,
) -> str | None:
    """Name why an empty plan is not evidence about the day, or return ``None``.

    A dry run may only exit 0 after it read a complete roster. An unsettled
    frame, a popup cover, an unclassified page, the empty-boost load fault, or a
    coin page whose inline rows never appeared is an incomplete read, not an
    empty day.
    """
    last = waits[-1] if waits else None
    last_state = frame_state
    if last_state is ScreenState.POPUP:
        reason = 'surface_popup: a popup covers the coin page and a dry run cannot dismiss it'
    elif surface is Surface.EMPTY_BOOST:
        reason = 'surface_empty_boost: the Coins boost page was still the documented load fault'
    elif surface is Surface.NON_APP:
        reason = 'surface_non_app: a clock/launcher surface is in the foreground, not the AliExpress app'
    elif surface is Surface.UNKNOWN:
        if roster.empty:
            reason = 'surface_unknown: the coin page did not render'
        else:
            rows = ', '.join(entry.title for entry in roster.entries)
            reason = f'surface_unverified: task rows were read but the coin page marker was missing (rows: {rows})'
    elif surface is Surface.INLINE_SUMMARY:
        reason = (
            'surface_inline_summary: the coin page rendered the four-row Daily coins summary; '
            'it is an entry point, not a dispatch source'
        )
    elif roster.card_structure_failures and not roster.dispatchable_entries:
        reason = (
            'surface_incomplete: the task surface named task titles but no legible card structure '
            f'({roster.card_structure_failures} title(s) without subtitle, reward or checkmark)'
        )
        if content_waits:
            reason = (
                f'{reason} (row wait {content_waits[-1]["status"]}) '
                f'at the {cast(float, content_waits[-1]["bound"]):g}s deadline'
            )
    elif not roster.empty:
        if stable_waits and stable_waits[-1]['status'] != 'satisfied':
            reason = 'surface_unverified: task rows were read but the surface never settled'
        elif roster_waits and roster_waits[-1]['status'] != 'satisfied':
            reason = 'surface_unverified: task rows were read but the row set never settled'
        elif roster.scroll_attempts and roster.incomplete:
            # Absence is evidence only from a read that was proved complete.
            reason = (
                f'surface_incomplete: the scrolled boost list was not read completely '
                f'({roster.count} row(s) after {roster.scroll_attempts} scroll(s); '
                f'bound={roster.scroll_limit_reached}, surface_lost={roster.scroll_surface_lost})'
            )
        else:
            return None
    elif surface is Surface.ROWS_ABSENT:
        reason = 'surface_rows_incomplete: the coin page rendered but its task rows did not'
        if content_waits:
            reason = (
                f'{reason} (row wait {content_waits[-1]["status"]}) '
                f'at the {cast(float, content_waits[-1]["bound"]):g}s deadline'
            )
        else:
            reason = f'{reason} (no row wait was possible)'
    else:
        reason = 'surface_incomplete: the task surface rendered but no task row could be read'
        if content_waits:
            reason = (
                f'{reason} (row wait {content_waits[-1]["status"]}) '
                f'at the {cast(float, content_waits[-1]["bound"]):g}s deadline'
            )

    if last is not None:
        history = ' -> '.join(state.value for state in last.history)
        reason = f'{reason} (states={history}; settled={last.settled})'
    elif stable_waits:
        reason = f'{reason} (initial state {initial_state.value})'
    else:
        reason = f'{reason} (initial state {initial_state.value}; no settle wait)'
    if stable_waits:
        reason = (
            f'{reason}; stability wait {stable_waits[-1]["status"]} after '
            f'{cast(float, stable_waits[-1]["elapsed"]):g}s of '
            f'{cast(float, stable_waits[-1]["bound"]):g}s'
        )
    if roster_waits:
        reason = (
            f'{reason}; row-set wait {roster_waits[-1]["status"]} after '
            f'{cast(float, roster_waits[-1]["elapsed"]):g}s of '
            f'{cast(float, roster_waits[-1]["bound"]):g}s'
        )
    if settle_note is not None:
        reason = f'{reason}; {settle_note}'
    return reason


def _discover_or_fallback(
    context: RunContext,
    controller: Controller,
    *,
    on_dismiss: Callable[[DismissReport], None] | None = None,
    after_first_navigation: Callable[[SurfaceRoute], None] | None = None,
) -> tuple[Roster, str | None]:
    """Open the best task surface, or enumerate what the current frame shows.

    The measured boost route occasionally ignores the first ``Earn more`` tap;
    the coin page still renders its inline rows. A route timeout must not throw
    away a night that can be worked, so the engine classifies the frame it is on
    and enumerates that surface instead. The fallback is recorded in the report
    so a systemic route failure is visible rather than silent.
    """
    log = context.logger if context.logger is not None else LOG
    try:
        return (
            discover_roster(
                controller,
                context.capture,
                context.corpus,
                context.catalogue,
                navigate=context.navigate,
                after_first_navigation=after_first_navigation,
                refresh=True,
                scroll=context.scroll_rosters,
                templates=context.templates,
                timeout=DEFAULT_BOOST_TIMEOUT,
                interval=DEFAULT_BOOST_INTERVAL,
                settle=context.config.settle_seconds,
                clock=context.clock,
                sleep=context.sleep,
                logger=log,
                on_dismiss=on_dismiss,
            ),
            None,
        )
    except RunInterrupted:
        raise
    except PopupUnclosable:
        # A modal that cannot be dismissed safely fails the run loudly; falling
        # back to the surface underneath it would be the blind tap the brief
        # forbids (FR-2).
        raise
    except AppLoggedOut:
        raise
    except StateTimeout as exc:
        detail = f'{type(exc).__name__}: {exc}'
        log.warning('%s', _event('route_fallback', detail=detail))
        frame = _capture(context.capture)
        _guard_signed_in(context, frame)
        surface = classify_surface(frame)
        if surface in (
            Surface.BOOST_PAGE,
            Surface.EMPTY_BOOST,
            Surface.ROWS_PRESENT,
            Surface.ROWS_ABSENT,
            Surface.INLINE_SUMMARY,
        ):
            roster = (
                collect_roster(
                    controller,
                    context.capture,
                    context.catalogue,
                    frame,
                    route=DiscoveryRoute.INLINE,
                    settle=context.config.settle_seconds,
                    sleep=context.sleep,
                    start_at_top=True,
                )
                if surface is Surface.BOOST_PAGE and context.scroll_rosters
                else enumerate_roster(frame, context.catalogue, route=DiscoveryRoute.INLINE)
            )
            roster = replace(
                roster,
                surface_variant=surface,
                routes_taken=(SurfaceRoute.SHORTCUT,),
                refresh_attempted=True,
            )
        else:
            roster = Roster(
                entries=(),
                route=None,
                catalogue_version=context.catalogue.version,
                default_deny_reason=context.catalogue.default_deny_reason,
                surface_variant=surface,
                routes_taken=(SurfaceRoute.SHORTCUT,),
                refresh_attempted=True,
            )
        return roster, detail


def _dispatch_entry(context: RunContext, controller: Controller, entry: RosterEntry) -> EngineResult:
    spec = _spec(entry)
    category = spec.category
    if category not in _EXECUTORS:
        raise ValueError(f'{category.value!r} has no executor')
    authorization_of(entry)
    common: dict[str, Any] = {
        'navigate': context.navigate,
        'templates': context.templates,
        'route': SurfaceRoute.SHORTCUT,
        'settle': context.config.settle_seconds,
        'clock': context.clock,
        'sleep': context.sleep,
        'logger': context.logger,
    }

    if category is TaskCategory.SIGN_IN:
        return _run_signin(context, controller, entry, spec, common)
    if category is TaskCategory.QUIZ:
        return _from_executor(
            run_quiz_task(controller, context.capture, context.corpus, context.state, entry, **common)
        )
    if category is TaskCategory.BROWSE:
        return _from_executor(
            run_search_task(controller, context.capture, context.corpus, context.state, entry, **common),
        )
    if category is TaskCategory.BROWSE_WAIT:
        browse_options = dict(common)
        if context.app_foreground is not None:
            browse_options['app_foreground'] = context.app_foreground
        if context.warm_start is not None:
            browse_options['warm_start'] = context.warm_start
        if context.record_foreground_loss is not None:
            browse_options['record_foreground_loss'] = context.record_foreground_loss
        return _from_executor(
            run_browse_task(controller, context.capture, context.corpus, context.state, entry, **browse_options),
        )
    if category is TaskCategory.ITEM_TAP:
        if context.record_round_grid is not None:
            common['record_round_grid'] = context.record_round_grid
        return _from_executor(
            run_surprise_task(controller, context.capture, context.corpus, context.state, entry, **common),
        )
    if category is TaskCategory.SHORTCUT_VISIT:
        shortcut_options = dict(common)
        if context.app_foreground is not None:
            shortcut_options['app_foreground'] = context.app_foreground
        if context.shortcut_present is not None:
            shortcut_options['shortcut_present'] = context.shortcut_present
        if context.launch_shortcut is not None:
            shortcut_options['launch_shortcut'] = context.launch_shortcut
        if context.remove_shortcut is not None:
            shortcut_options['remove_shortcut'] = context.remove_shortcut
        return _from_executor(
            run_shortcut_visit_task(
                controller,
                context.capture,
                context.corpus,
                context.state,
                entry,
                **shortcut_options,
            ),
        )
    if category is TaskCategory.NOTIFICATION:
        notification_options = dict(common)
        if context.notification_permission_probe is not None:
            notification_options['permission_probe'] = context.notification_permission_probe
        if context.notification_permission_grant is not None:
            notification_options['permission_grant'] = context.notification_permission_grant
        return _from_executor(
            run_notifications_task(
                controller,
                context.capture,
                context.corpus,
                context.state,
                entry,
                **notification_options,
            ),
        )
    raise ValueError(f'{category.value!r} has no executor')  # pragma: no cover - guarded above


@contextmanager
def _task_budget(context: RunContext, deadline: float) -> Iterator[None]:
    """Make the run's wall-clock budget active inside one task dispatch.

    The outer loop can only check the budget between dispatches. An executor
    that keeps capturing and sleeping could therefore run far past it, so the
    same deadline is applied to the task's own injected seams: every clock read,
    sleep and capture checks it. A blocked adb call is separately bounded by its
    subprocess timeout (30 s for a capture, 10 s for an input command), so the
    worst adb overrun is one in-flight command rather than an arbitrary task
    tail. A native OCR/PIL call has no in-process timeout.
    """
    clock = context.clock
    sleep = context.sleep
    capture = context.capture

    def check() -> float:
        value = clock()
        if value >= deadline:
            raise RunBudgetExceeded('the wall-clock budget ended while a task was running')
        return value

    def guarded_sleep(seconds: float) -> None:
        remaining = deadline - clock()
        sleep(min(seconds, max(0.0, remaining)))
        if remaining <= seconds:
            raise RunBudgetExceeded('the wall-clock budget ended during a task sleep')

    def guarded_capture() -> Snapshot:
        check()
        frame = _capture(capture)
        check()
        return frame

    guard = guard_of_capture(capture)
    if guard is not None:
        setattr(guarded_capture, _SAFETY_GUARD_ATTRIBUTE, guard)
    context.clock = check
    context.sleep = guarded_sleep
    context.capture = guarded_capture
    try:
        yield
    finally:
        context.clock = clock
        context.sleep = sleep
        context.capture = capture


def _dispatch_with_retry(
    context: RunContext,
    controller: Controller,
    entry: RosterEntry,
    *,
    on_attempt: Callable[[], None] | None = None,
    recorder: FailureRecorder | None = None,
) -> EngineResult:
    """Dispatch one row once; the outer pass loop owns the task retry.

    A result that records a tap, key or page press is never re-run, because the
    first attempt may already have changed the account (FR-5's "never re-press
    a claimed card"). The outer loop re-enumerates before a safe retry, so this
    function only dispatches and applies the signed-out guard.

    A row that acted without proof in an earlier run is marked in the daily
    state. Its next dispatch first re-reads the task surface: a fresh row with
    its unclaimed ``GO`` affordance may proceed, while a claimed/gone row is
    reported ``already_done`` without a tap. An unreadable re-check fails the
    task retryably instead of guessing.
    """
    log = context.logger if context.logger is not None else LOG
    try:
        authorized = _authorize(context, entry)
    except PolicyRefused as exc:
        _clear_acted_marker(context, entry.key)
        refusal = exc.refusal
        return EngineResult(
            outcome='skipped',
            verification='policy',
            detail=f'{refusal.code}: {refusal.reason}',
            completed=False,
            payload=refusal.as_dict(),
        )

    if recorder is not None:
        recorder.begin(
            key=authorized.key if authorized.key is not None else authorized.title.casefold(),
            title=authorized.title,
            category=authorized.spec.category.value if authorized.spec is not None else None,
        )

    if authorized.key is not None and context.state.is_acted_unverified(authorized.key):
        try:
            readable, fresh = _recheck_acted_row(context, controller, authorized)
        except RunAborted as exc:
            _flush_abort_recording(context, recorder, code=exc.code.value, detail=exc.reason)
            raise
        except RunInterrupted as exc:
            _flush_abort_recording(context, recorder, code=_interrupt_code(exc), detail=str(exc))
            raise
        except BaseException:
            if recorder is not None:
                recorder.abandon()
            raise
        if not readable:
            result = EngineResult(
                outcome='failed',
                verification='acted_recheck_unavailable',
                detail=(
                    f'{authorized.title!r} acted without proof in an earlier run and the fresh frame '
                    'could not prove the row is still claimable; no tap was issued'
                ),
                completed=False,
                payload={'key': authorized.key, 'recheck': 'unreadable'},
                failure=failure(FailureCode.TASK_UNVERIFIED, detail='the acted-row re-check was unreadable'),
                acted=False,
            )
            _record_attempt_result(context, recorder, result)
            return result
        if fresh is None:
            # Keep the marker: the row's control may still be present on a
            # partial/stale roster, so a later dispatch must re-check again
            # rather than tap without proof.
            result = EngineResult(
                outcome='skipped',
                verification='already_done',
                detail=(
                    f'{authorized.title!r} acted without proof in an earlier run and the fresh surface '
                    'shows it already claimed; no tap was issued'
                ),
                completed=False,
                payload={'key': authorized.key, 'recheck': 'claimed'},
            )
            _record_attempt_result(context, recorder, result)
            return result
        authorized = _authorize(context, fresh)
        log.info('%s', _event('acted_recheck', key=authorized.key, claimable=True))

    if on_attempt is not None:
        on_attempt()
    try:
        result = _attempt_dispatch(context, controller, authorized)
    except RunAborted as exc:
        _flush_abort_recording(context, recorder, code=exc.code.value, detail=exc.reason)
        raise
    except RunInterrupted as exc:
        _flush_abort_recording(context, recorder, code=_interrupt_code(exc), detail=str(exc))
        raise
    except BaseException:
        if recorder is not None:
            recorder.abandon()
        raise
    # Persist the safety marker before the signed-out guard: if the session
    # expired after the task acted, the next run still needs the re-check.
    _remember_acted_result(context, authorized, result)
    _record_attempt_result(context, recorder, result)
    if not result.completed:
        # A failed task is the first place a session that expired mid-walk is
        # visible. Detect it before the next pass, so a signed-out app stops
        # the run instead of producing more task failures.
        _guard_signed_in(context, _capture(context.capture))
    return result


def _record_attempt_result(context: RunContext, recorder: FailureRecorder | None, result: EngineResult) -> None:
    """Let the recorder discard a success/skip or write one failed attempt's artifact."""
    if recorder is None:
        return
    window = context.safety.recovering() if result.outcome == 'failed' and context.safety is not None else nullcontext()
    with window:
        recorder.finish(
            outcome=result.outcome,
            verification=result.verification,
            detail=result.detail,
            completed=result.completed,
            failure_code=None if result.failure is None else result.failure.code.value,
            payload=result.payload,
        )


def _interrupt_code(exc: RunInterrupted) -> str:
    """Name a budget stop separately from an operator/scheduler stop."""
    return FailureCode.BUDGET_EXHAUSTED.value if isinstance(exc, RunBudgetExceeded) else 'stopped'


def _flush_abort_recording(
    context: RunContext,
    recorder: FailureRecorder | None,
    *,
    code: str,
    detail: str,
) -> None:
    """Write the frames already buffered when a run-level abort or stop arrives."""
    if recorder is None:
        return
    window = context.safety.recovering() if context.safety is not None else nullcontext()
    with window:
        recorder.finish(
            outcome='failed',
            verification=code,
            detail=detail,
            completed=False,
            failure_code=code,
            payload={'abort': {'code': code, 'reason': detail}},
            aftermath=False,
        )


def _recheck_acted_row(
    context: RunContext,
    controller: Controller,
    entry: RosterEntry,
) -> tuple[bool, RosterEntry | None]:
    """Re-read the task surface before re-dispatching an acted-but-unproven row.

    Returns ``(readable, fresh)``. ``fresh`` is the entry to dispatch when the
    row still shows its unclaimed control. ``None`` with ``readable=True`` means
    the row is gone or checked on a complete surface, so it is already done.
    ``readable=False`` means absence is not evidence (an inline/partial surface
    or a failed read) and the task must stay retryable without a tap.
    """
    log = context.logger if context.logger is not None else LOG
    key = entry.key
    try:
        opened = open_boost_list(
            controller,
            context.capture,
            context.corpus,
            templates=context.templates,
            timeout=DEFAULT_BOOST_TIMEOUT,
            interval=DEFAULT_BOOST_INTERVAL,
            settle=context.config.settle_seconds,
            clock=context.clock,
            sleep=context.sleep,
            logger=log,
        )
        _guard_signed_in(context, opened.snapshot)
    except RunAborted, RunInterrupted:
        raise
    except AppLoggedOut:
        raise
    except Exception as exc:
        log.warning('%s', _event('acted_recheck_failed', key=key, detail=f'{type(exc).__name__}: {exc}'))
        return False, None

    surface = classify_surface(opened.snapshot)
    if surface is Surface.INLINE_SUMMARY:
        # The four-row summary is an entry point; a row still showing an action
        # on it is not proof that a dispatch is safe (issue #183).
        return False, None
    top_roster = enumerate_roster(opened.snapshot, context.catalogue, route=opened.route)
    fresh = next((candidate for candidate in top_roster.entries if candidate.key == key), None)
    if fresh is None and surface is Surface.BOOST_PAGE and context.scroll_rosters:
        fresh_roster = collect_roster(
            controller,
            context.capture,
            context.catalogue,
            opened.snapshot,
            route=opened.route,
            settle=context.config.settle_seconds,
            sleep=context.sleep,
            start_at_top=True,
        )
        fresh = next((candidate for candidate in fresh_roster.entries if candidate.key == key), None)
        if fresh is None and fresh_roster.incomplete:
            # A truncated or partly split list is not proof that the row is
            # gone. Keep the acted marker and the task retryable.
            return False, None
    if fresh is not None:
        if fresh.claimed:
            # The fresh card has no action because it is already claimed. That
            # is positive evidence the earlier action applied.
            return True, None
        if fresh.progress is not None and fresh.progress.complete:
            return True, None
        return True, fresh
    if surface is Surface.BOOST_PAGE:
        # The populated boost list is a complete surface: a missing row there
        # proves the task is gone/claimed, unlike the inline coin page.
        return True, None
    return False, None


def _remember_acted_result(context: RunContext, entry: RosterEntry, result: EngineResult) -> None:
    """Keep the acted-but-unproven marker only while the row is still retryable."""
    key = entry.key
    if key is None:  # pragma: no cover - _authorize only returns allowed rows
        return
    terminal = (
        result.completed or result.outcome != 'failed' or (result.failure is not None and not result.failure.retryable)
    )
    # A missing row without a cleared dwell chip is rotation, not proof the tap
    # completed. Do not mark it acted-unproven: that marker would turn the next
    # missing row into a terminal `already_done`, reintroducing the false claim.
    unproven_rotation = result.verification == 'chip_not_cleared'
    if terminal or unproven_rotation:
        _clear_acted_marker(context, key)
    elif result.acted:
        _mark_acted_unverified(context, key)


def _mark_acted_unverified(context: RunContext, key: str) -> None:
    """Record an action whose effect could not be proved, without failing the run."""
    try:
        context.state.mark_acted_unverified(key)
    except Exception as exc:
        _log_state_marker_failure(context, key, exc)


def _clear_acted_marker(context: RunContext, key: str | None) -> None:
    if key is None:
        return
    try:
        context.state.clear_acted_unverified(key)
    except Exception as exc:
        _log_state_marker_failure(context, key, exc)


def _log_state_marker_failure(context: RunContext, key: str, exc: Exception) -> None:
    log = context.logger if context.logger is not None else LOG
    log.warning(
        '%s',
        _event('state_acted_marker_failed', key=key, detail=f'{type(exc).__name__}: {exc}'),
    )


def _authorize(context: RunContext, entry: RosterEntry) -> RosterEntry:
    """Resolve, record and authorise one row at the single dispatch point."""
    gate = context.gate
    if gate is None:
        gate = DispatchGate(context.catalogue, logger=context.logger)
        context.gate = gate
    return gate.authorize(entry)


def _attempt_dispatch(
    context: RunContext,
    controller: Controller,
    entry: RosterEntry,
) -> EngineResult:
    try:
        guard = context.safety
        if guard is None:  # pragma: no cover - run_once always installs one
            return _dispatch_entry(context, controller, entry)
        with guard.task(entry.title, key=entry.key):
            return _dispatch_entry(context, controller, entry)
    except RunInterrupted:
        raise
    except RunAborted as exc:
        if exc.code is not AbortCode.UNEXPECTED_SCREEN:
            raise
        # A task that ran into a screen the classifier cannot name has already
        # failed. Drive back to the coins page first; only an unrecoverable
        # screen is the run's problem (#83).
        return _recover_task_screen(context, controller, entry, exc)
    except Exception as exc:
        named = _task_exception(exc)
        if named.abort_run:
            raise
        detail = f'{type(exc).__name__}: {exc}'
        return EngineResult(
            outcome='failed',
            verification='error',
            detail=detail,
            completed=False,
            payload={'error': detail},
            failure=named,
            acted=True,
        )


def _reset_retry_trigger(result: EngineResult) -> str | None:
    """Name the retryable fault a reset may fix, or return ``None`` (#168).

    Only a failed dispatch whose taxonomy class is a navigation/state fault is
    eligible. Policy refusals and genuinely absent/claimed rows are ``skipped``
    by their executors and never reach here; a non-retryable failure is likewise
    recorded once. The returned string is the evidence name (for example
    ``return_failed`` or ``task_unverified``) used as the reset's trigger.
    """
    if result.completed or result.outcome != 'failed':
        return None
    if result.verification in _NON_RETRYABLE_VERIFICATIONS:
        return None
    named = result.failure
    if named is None:
        return result.verification or 'failed'
    if not named.retryable or named.code not in _RESET_RETRYABLE_CODES:
        return None
    return result.verification or named.code.value


def _is_abort_run_failure(exc: BaseException) -> bool:
    """Whether a reset exception belongs to the run-level taxonomy, not the route.

    A capture/device failure, an unclosable popup or an internal bug keeps its
    named code; only a route-local timeout or similar becomes ``still_failed``
    and the reset's own unexpected-screen abort (#168).
    """
    named = classify_exception(exc, default=FailureCode.INTERNAL_ERROR)
    return named is not None and named.abort_run


def _reset_to_known_good(
    context: RunContext,
    controller: Controller,
    *,
    trigger: str,
    on_dismiss: Callable[[DismissReport], None] | None = None,
    snapshot: Snapshot | None = None,
    force_reentry: bool = False,
) -> ResetResult:
    """Reach the settled coins page through the measured shortcut route.

    The existing return route does the bounded navigation, popup sweep and
    proof poll. This wrapper then requires the surface classifier to name the
    coin page (not a boost sheet, product page or redeem overlay) and the frame
    classifier to say it has settled. A page that is still loading is given the
    same coin-page wait the discovery path uses before the reset is called
    failed. The unexpected-screen streak is suspended for the window because the
    screen has already been attributed to the task or start-of-run read.

    ``snapshot`` is the frame the caller already has. ``force_reentry`` makes
    the return route fire even when that frame is already a coin page, which is
    how #178 tells a stale overnight page from today's; the ordinary return
    route would accept the stale page without navigating.
    """
    log = context.logger if context.logger is not None else LOG
    window = context.safety.recovering() if context.safety is not None else nullcontext()
    frame: Snapshot | None = None
    error: str | None = None
    returned_attempts = 0
    returned = False
    history: list[str] = []
    navigations: list[str] = []

    with window:
        try:
            result = return_to_coins_page(
                controller,
                context.capture,
                context.corpus,
                context.navigate,
                snapshot=snapshot,
                templates=context.templates,
                route=SurfaceRoute.SHORTCUT,
                attempts=RESET_ATTEMPTS,
                force_reentry=force_reentry,
                settle=context.config.settle_seconds,
                clock=context.clock,
                sleep=context.sleep,
                logger=log,
                on_dismiss=on_dismiss,
            )
        except RunAborted, RunInterrupted, AppLoggedOut:
            raise
        except Exception as exc:
            if _is_abort_run_failure(exc):
                raise
            error = f'{type(exc).__name__}: {exc}'
        else:
            returned = result.returned
            returned_attempts = result.attempts
            error = result.error
            frame = result.snapshot
            history.extend(result.history)
            navigations.extend(route.value for route in result.navigations)
            if (
                returned
                and frame is not None
                and not is_known_good_coins_page(frame)
                and not result.reentered
                and classify_surface(frame) in KNOWN_GOOD_SURFACES
            ):
                # The return route accepts a coin-page-shaped frame without
                # firing the shortcut, because its identity is structural. When
                # the state is still unsettled (the 2026-12-04 restyled card was
                # read as a POPUP), asking it to dismiss that "popup" is how an
                # ambiguous start-of-run frame became a fatal popup_unclosable.
                # Re-enter the known-good page for real and re-read instead. A
                # genuine overlay survives this, reaches the dismissal below and
                # is still fatal when it is proven unclosable.
                try:
                    reentry = return_to_coins_page(
                        controller,
                        context.capture,
                        context.corpus,
                        context.navigate,
                        snapshot=frame,
                        templates=context.templates,
                        route=SurfaceRoute.SHORTCUT,
                        attempts=RESET_ATTEMPTS,
                        force_reentry=True,
                        settle=context.config.settle_seconds,
                        clock=context.clock,
                        sleep=context.sleep,
                        logger=log,
                        on_dismiss=on_dismiss,
                    )
                except RunAborted, RunInterrupted, AppLoggedOut:
                    raise
                except Exception as exc:
                    if _is_abort_run_failure(exc):
                        raise
                    error = f'{type(exc).__name__}: {exc}'
                else:
                    returned = reentry.returned
                    returned_attempts += reentry.attempts
                    error = reentry.error
                    frame = reentry.snapshot
                    history.extend(reentry.history)
                    navigations.extend(route.value for route in reentry.navigations)

            if returned and frame is not None and not is_known_good_coins_page(frame):

                def dismiss_popup(_snapshot: Snapshot) -> None:
                    dismissal = dismiss_after(
                        controller,
                        context.capture,
                        context.corpus,
                        templates=context.templates,
                        settle=context.config.settle_seconds,
                        clock=context.clock,
                        sleep=context.sleep,
                        logger=log,
                    )
                    if on_dismiss is not None:
                        on_dismiss(dismissal)

                try:
                    arrival = wait_for_coin_page(
                        context.capture,
                        timeout=DEFAULT_BOOST_TIMEOUT,
                        interval=DEFAULT_BOOST_INTERVAL,
                        clock=context.clock,
                        sleep=context.sleep,
                        dismiss_popup=dismiss_popup,
                    )
                except RunAborted, RunInterrupted, AppLoggedOut:
                    raise
                except Exception as exc:
                    if _is_abort_run_failure(exc):
                        raise
                    error = f'{type(exc).__name__}: {exc}'
                else:
                    frame = arrival.snapshot
                    history.extend(state.value for state in arrival.history)
        if frame is None:
            try:
                frame = _capture(context.capture)
            except RunAborted, RunInterrupted, AppLoggedOut:
                raise
            except Exception as exc:
                if _is_abort_run_failure(exc):
                    raise
                error = f'{type(exc).__name__}: {exc}'

    state_name = classify(frame).state.value if frame is not None else None
    surface_name = classify_surface(frame).value if frame is not None else None
    recovered = returned and frame is not None and is_known_good_coins_page(frame)
    if recovered:
        detail = f'a settled coins page was proven after {returned_attempts} shortcut attempt(s)'
    else:
        detail = f'the coins page was not proven after {RESET_ATTEMPTS} bounded shortcut attempt(s)'
        if error:
            detail = f'{detail}; {error}'
    log.log(
        logging.INFO if recovered else logging.WARNING,
        '%s',
        _event(
            'surface_reset',
            trigger=trigger,
            outcome='recovered' if recovered else 'still_failed',
            attempts=returned_attempts,
            surface=surface_name,
            state=state_name,
            detail=detail,
        ),
    )
    return ResetResult(
        recovered=recovered,
        attempts=returned_attempts,
        detail=detail,
        surface=surface_name,
        state=state_name,
        snapshot=frame,
        history=tuple(history),
        navigations=tuple(navigations),
    )


def _reset_abort(context: RunContext, *, trigger: str, reset: ResetResult) -> RunAborted:
    """Turn a failed reset into the run's named, bounded failure (#168)."""
    frame = reset.snapshot
    screen = _screen_for_frame(frame) if frame is not None else None
    if screen is None and context.safety is not None:
        screen = context.safety.last_screen
    if screen is None:
        screen = ScreenReport(
            state='unknown',
            surface='unknown',
            labels=(),
            fingerprint='unknown/unknown/no-frame',
        )
    reason = (
        f'{trigger}; the reset could not reach the known-good coins page after '
        f'{RESET_ATTEMPTS} bounded shortcut attempt(s): {reset.detail}'
    )
    return RunAborted(code=AbortCode.UNEXPECTED_SCREEN, reason=reason, screen=screen, snapshot=frame)


def _screen_for_frame(frame: Snapshot) -> ScreenReport:
    """Describe one frame with the same fingerprint the safety guard uses."""
    return _screen_report(frame, classify(frame).state, classify_surface(frame))


def _fresh_entry(roster: Roster | None, entry: RosterEntry) -> RosterEntry | None:
    """Find the retried row in a fresh observation, never a stale coordinate."""
    if roster is None:
        return None
    identity = _identity(entry)
    for candidate in roster.entries:
        if _identity(candidate) == identity:
            return candidate
    return None


def _reset_retry_task(
    context: RunContext,
    controller: Controller,
    observer: RosterObserver,
    report: RunReport,
    entry: RosterEntry,
    first: EngineResult,
    *,
    trigger: str,
    on_attempt: Callable[[], None],
    recorder: FailureRecorder | None,
    on_dismiss: Callable[[DismissReport], None] | None,
) -> tuple[EngineResult | None, RecoveryRecord, bool]:
    """Reset, re-observe and retry one failed dispatch exactly once (#168).

    The retried row is resolved from the fresh observation, never from the
    failed frame's coordinates. If the row is no longer dispatchable, or the
    reset cannot reach the coins page, no blind tap is issued. The caller keeps
    the first result in that case and records the recovery's own verdict.
    """
    log = context.logger if context.logger is not None else LOG
    reset = _reset_to_known_good(
        context,
        controller,
        trigger=trigger,
        on_dismiss=on_dismiss,
    )
    if not reset.recovered:
        record = RecoveryRecord(
            scope='task',
            trigger=trigger,
            outcome='still_failed',
            detail=reset.detail,
            task=entry.title,
            key=entry.key,
            attempts=reset.attempts,
            surface=reset.surface,
        )
        report.record_recovery(record)
        log.warning(
            '%s',
            _event(
                'task_recovery',
                key=entry.key,
                title=entry.title,
                trigger=trigger,
                outcome=record.outcome,
                reset=reset.as_dict(),
            ),
        )
        raise _reset_abort(context, trigger=trigger, reset=reset)

    observation = _observe(
        context,
        controller,
        observer,
        route=None,
        on_dismiss=on_dismiss,
    )
    _record_policy_skips(report, observation.roster if observation is not None else observer.roster, logger=log)
    report.observations = observer.sequence
    fresh_roster = (
        observation.roster
        if observation is not None
        and observation.roster is not None
        and not observation.failed
        and not observation.cap_reached
        else None
    )
    fresh = _fresh_entry(fresh_roster, entry)
    retry: EngineResult | None = None
    gone_on_complete_surface = (
        fresh is None
        and fresh_roster is not None
        and fresh_roster.surface_variant is Surface.BOOST_PAGE
        and not fresh_roster.incomplete
    )
    settled_after_reset = gone_on_complete_surface or (
        fresh is not None and not _fresh_entry_is_dispatchable(fresh, context.state)
    )
    if fresh is not None and not settled_after_reset:
        retry = _dispatch_with_retry(
            context,
            controller,
            fresh,
            on_attempt=on_attempt,
            recorder=recorder,
        )

    retry_outcome = 'not retried' if retry is None else retry.outcome
    outcome = 'recovered' if retry is not None and retry.completed else 'still_failed'
    detail = f'{reset.detail}; retry: {retry_outcome}'
    record = RecoveryRecord(
        scope='task',
        trigger=trigger,
        outcome=outcome,
        detail=detail,
        task=entry.title,
        key=entry.key,
        attempts=reset.attempts,
        surface=reset.surface,
        retry=None if retry is None else retry.as_dict(),
    )
    report.record_recovery(record)
    log.log(
        logging.INFO if outcome == 'recovered' else logging.WARNING,
        '%s',
        _event(
            'task_recovery',
            key=entry.key,
            title=entry.title,
            trigger=trigger,
            outcome=outcome,
            reset=reset.as_dict(),
            retry=retry_outcome,
            retry_verification=None if retry is None else retry.verification,
            retry_completed=None if retry is None else retry.completed,
            first=first.detail,
        ),
    )
    return retry, record, settled_after_reset


def _fresh_entry_is_dispatchable(entry: RosterEntry, state: DailyStateStore) -> bool:
    """Whether a re-observed row still has an unclaimed action to retry."""
    return (
        entry.allowed
        and entry.spec is not None
        and entry.dispatch_target is not None
        and state.count(entry.spec.key) < entry.spec.max_per_run
    )


def _recover_task_screen(
    context: RunContext,
    controller: Controller,
    entry: RosterEntry,
    abort: RunAborted,
) -> EngineResult:
    """Fail one task on its unknown screen, or abort if the coins page is lost.

    The return is the same bounded shortcut route every executor uses, but the
    guard's unexpected-screen streak is suspended for the window: the screen has
    already been attributed to this task, and recovery must get all its attempts
    before the night is called unrecoverable. A successful return records
    ``task_unverified`` with the screen in the task payload and leaves
    ``report.abort`` unset; a failed one raises the run-level abort.
    """
    log = context.logger if context.logger is not None else LOG
    window = context.safety.recovering() if context.safety is not None else nullcontext()
    log.warning(
        '%s',
        _event(
            'task_screen_recovery',
            key=entry.key,
            title=entry.title,
            screen=abort.screen.as_dict(),
            attempts=TASK_RECOVERY_ATTEMPTS,
        ),
    )
    with window:
        recovered = return_to_coins_page(
            controller,
            context.capture,
            context.corpus,
            context.navigate,
            snapshot=None,
            templates=context.templates,
            route=SurfaceRoute.SHORTCUT,
            attempts=TASK_RECOVERY_ATTEMPTS,
            settle=context.config.settle_seconds,
            clock=context.clock,
            sleep=context.sleep,
            logger=log,
        )

    frame = recovered.snapshot
    recovered_state = classify(frame).state if frame is not None else ScreenState.UNKNOWN
    if not recovered.returned or frame is None or recovered_state is ScreenState.UNKNOWN:
        reason = (
            f'{entry.title!r} hit an unknown screen and the coins page was not recovered '
            f'after {TASK_RECOVERY_ATTEMPTS} shortcut attempts: {abort.reason}'
        )
        if recovered.error:
            reason = f'{reason}; return error={recovered.error}'
        raise RunAborted(
            code=AbortCode.UNEXPECTED_SCREEN,
            reason=reason,
            screen=abort.screen,
            snapshot=abort.snapshot,
        )

    screen_detail = abort.screen.summary
    detail = f'{abort.reason}; screen={screen_detail}; recovered to the coins page'
    return EngineResult(
        outcome='failed',
        verification=AbortCode.UNEXPECTED_SCREEN.value,
        detail=detail,
        completed=False,
        payload={
            'key': entry.key,
            'title': entry.title,
            'error': abort.reason,
            'screen': abort.screen.as_dict(),
            'recovery': recovered.as_dict(),
        },
        failure=failure(FailureCode.TASK_UNVERIFIED, detail=f'{abort.reason}; screen={screen_detail}'),
        acted=True,
    )


def _task_exception(exc: BaseException) -> Failure:
    """Name an executor exception without turning a task timeout into a night out."""
    named = classify_exception(exc, default=FailureCode.TASK_UNVERIFIED)
    if named is None:  # pragma: no cover - RunInterrupted is re-raised by the caller
        raise exc
    if named.code is FailureCode.NAVIGATION_FAILED:
        # A page that did not open inside a task is that task's failure; the
        # run-level route has its own retry and fallback in _discover_or_fallback.
        return task_failure(exc)
    return named


def _retry_stage(context: RunContext, stage: str, action: Callable[[], Any]) -> Any:
    """Run one stage, spending at most its policy's retry after an exponential pause."""
    log = context.logger if context.logger is not None else LOG
    try:
        return action()
    except RunAborted, RunInterrupted:
        raise
    except Exception as exc:
        named = classify_exception(exc, default=FailureCode.INTERNAL_ERROR)
        if named is None or not named.retryable or named.retry is not RetryScope.STAGE:
            raise
        delay = retry_delay(0)
        log.warning(
            '%s',
            _event(
                'failure_retry',
                code=named.code.value,
                scope=named.retry.value,
                stage=stage,
                delay_seconds=delay,
            ),
        )
        context.sleep(delay)
        return action()


def _guard_signed_in(context: RunContext, snapshot: Snapshot) -> None:
    """Stop the whole night at the first signed-out screen."""
    if not is_logged_out(snapshot):
        return
    log = context.logger if context.logger is not None else LOG
    log.warning('%s', _event('app_logged_out', detail='a sign-in prompt replaced the account surface'))
    raise AppLoggedOut('the app shows a sign-in prompt instead of the signed-in account')


def _retrying_capture(
    source: CaptureSource | Callable[[], Snapshot],
    *,
    sleep: Callable[[float], None],
    logger: logging.Logger | None = None,
    check_connected: Callable[[], None] | None = None,
) -> Callable[[], Snapshot]:
    """Wrap one capture seam with the taxonomy's single stage retry.

    A failed ``screencap`` is the mid-run network failure the issue names. The
    retry proves whether a blip recovered; when it does not, ``check_connected``
    asks adb for the serial's state so the failure is named ``device_offline``
    rather than an anonymous decode error.
    """
    log = logger if logger is not None else LOG

    def capture() -> Snapshot:
        try:
            return _capture(source)
        except FrameDecodeError:
            # The device answered; retrying the same undecodable frame helps
            # nobody and would only blur the cause.
            raise
        except SnapshotError as exc:
            delay = retry_delay(0)
            log.warning(
                '%s',
                _event(
                    'failure_retry',
                    code=FailureCode.DEVICE_OFFLINE.value,
                    scope=RetryScope.STAGE.value,
                    stage='capture',
                    delay_seconds=delay,
                    detail=f'{type(exc).__name__}: {exc}',
                ),
            )
            sleep(delay)
            try:
                return _capture(source)
            except FrameDecodeError:
                raise
            except SnapshotError:
                if check_connected is not None:
                    check_connected()
                raise

    return capture


def _run_signin(
    context: RunContext,
    controller: Controller,
    entry: RosterEntry,
    spec: AllowedTaskSpec,
    common: dict[str, Any],
) -> EngineResult:
    """Run both independent daily claims from the coin page.

    A roster can be the boost list, where the streak card is not visible, so the
    sign-in executor is given the measured shortcut route first. It then claims
    the streak and the boost row itself, using its own state checks for each.
    """
    authorization = authorization_of(entry)
    if context.state.done_today('daily_checkin') and context.state.done_today('boost_checkin'):
        return EngineResult(
            outcome='skipped',
            verification='state',
            detail='both daily sign-ins are already recorded done for today',
            completed=False,
            payload={'key': spec.key},
        )
    context.navigate(SurfaceRoute.SHORTCUT)
    result = claim_daily_signins(
        controller,
        context.capture,
        context.corpus,
        context.state,
        authorization=authorization,
        snapshot=None,
        templates=common['templates'],
        settle=common['settle'],
        clock=common['clock'],
        sleep=common['sleep'],
        logger=common['logger'],
    )
    claims = result.results
    # A completed claim must not hide an unverified one: the streak and the
    # boost check-in are independent, and the empty boost page makes the boost
    # claim unverified while the streak succeeds. Reporting ``completed`` from
    # the streak alone would swallow the miss (#84).
    completed = bool(result.completed) and not any(claim.unverified for claim in claims)
    if completed:
        outcome = 'completed'
    elif claims and all(claim.already_done for claim in claims):
        outcome = 'skipped'
    elif any(claim.unverified for claim in claims):
        outcome = 'failed'
    elif any(claim.unavailable for claim in claims):
        outcome = 'skipped'
    else:
        outcome = 'failed'
    verification = ','.join(sorted({claim.verification for claim in claims})) or 'state'
    detail = '; '.join(f'{claim.key}: {claim.outcome.value} ({claim.detail})' for claim in claims)
    return EngineResult(
        outcome=outcome,
        verification=verification,
        detail=detail,
        completed=completed,
        payload=result.as_dict(),
        failure=failure(FailureCode.TASK_UNVERIFIED, detail=detail) if outcome == 'failed' else None,
        acted=any(claim.tapped for claim in claims),
    )


_EXECUTOR_VERIFICATION_FAILURES: dict[str, FailureCode] = {
    'grant_unavailable': FailureCode.NOTIFICATION_GRANT_UNAVAILABLE,
}
"""Executor evidence that deserves its own named cause instead of ``task_unverified``."""


def _from_executor(result: ExecutorResult) -> EngineResult:
    payload = result.as_dict()
    if result.outcome.value == 'failed':
        code = _EXECUTOR_VERIFICATION_FAILURES.get(result.verification, FailureCode.TASK_UNVERIFIED)
        named: Failure | None = failure(code, detail=result.detail)
    elif result.outcome.value == 'surface_incomplete':
        named = failure(FailureCode.SURFACE_INCOMPLETE, detail=result.detail)
    else:
        named = None
    return EngineResult(
        outcome=result.outcome.value,
        verification=result.verification,
        detail=result.detail,
        completed=result.completed,
        payload=payload,
        failure=named,
        acted=_payload_acted(payload),
    )


def _payload_acted(payload: dict[str, Any]) -> bool:
    """Whether an executor result records any tap, key or entry press.

    An unproven task is only safe to re-run when it has not acted yet. The
    executors already record every tap in ``taps`` (and the browse executor its
    page presses), so this reads evidence that exists rather than guessing from
    the outcome string.
    """
    taps = payload.get('taps')
    if isinstance(taps, (list, tuple)) and taps:
        return True
    keys = payload.get('keys')
    if isinstance(keys, (list, tuple)) and keys:
        return True
    swipes = payload.get('swipes')
    if isinstance(swipes, (list, tuple)) and swipes:
        return True
    if payload.get('collect') is not None:
        return True
    presses = payload.get('presses')
    return isinstance(presses, int) and presses > 0


def _observer(
    context: RunContext,
    report: RunReport,
    roster: Roster,
    *,
    max_observations: int | None = None,
) -> RosterObserver:
    if max_observations is None:
        task_limit = resolve_task_budget(context.config, context.catalogue).limit
        sample_limit = _coverage_sample_limit(claimable_families=_coverage_family_count(context.catalogue))
        cap = task_limit + sample_limit + 2
    else:
        cap = max_observations
    return RosterObserver(
        context.catalogue,
        previous=roster,
        log=RosterLog.for_run(context.config.runs_dir, report.run_id),
        max_observations=max(2, cap),
        clock=context.wall_clock,
        settled_families=lambda: _settled_family_keys(context.state, context.catalogue),
        logger=context.logger,
    )


def _observe(
    context: RunContext,
    controller: Controller,
    observer: RosterObserver,
    *,
    route: DiscoveryRoute | None,
    on_dismiss: Callable[[DismissReport], None] | None = None,
) -> RosterObservation | None:
    """Re-open the task surface and log one fresh observation.

    Executors return to the coin page, so observing the frame they left would
    change the surface family and fail the diff. Opening the best list first is
    the same route #38 uses; a failure is logged and the previous roster stays.
    """
    log = context.logger if context.logger is not None else LOG
    try:
        opened = open_boost_list(
            controller,
            context.capture,
            context.corpus,
            templates=context.templates,
            timeout=DEFAULT_BOOST_TIMEOUT,
            interval=DEFAULT_BOOST_INTERVAL,
            settle=context.config.settle_seconds,
            clock=context.clock,
            sleep=context.sleep,
            logger=log,
            on_dismiss=on_dismiss,
        )
        _guard_signed_in(context, opened.snapshot)
        previous = observer.roster
        collected = (
            collect_roster(
                controller,
                context.capture,
                context.catalogue,
                opened.snapshot,
                route=opened.route if route is None else route,
                settle=context.config.settle_seconds,
                sleep=context.sleep,
                # A tapped sheet can still reopen at the app's remembered scroll
                # position, so a tap is not proof of the top. Prove it on every
                # read; a read that cannot prove its start is reported as
                # incomplete rather than passed off as a full enumeration
                # (#137, #221).
                start_at_top=True,
            )
            if context.scroll_rosters and previous is not None and previous.scroll_attempts > 0
            else None
        )
        return observer.observe(
            opened.snapshot,
            route=opened.route if route is None else route,
            roster=collected,
            timestamp=context.wall_clock(),
        )
    except RunAborted, RunInterrupted:
        raise
    except AppLoggedOut:
        raise
    except Exception as exc:
        log.warning('%s', _event('roster_observe_failed', detail=f'{type(exc).__name__}: {exc}'))
        try:
            frame = _capture(context.capture)
            _guard_signed_in(context, frame)
            return observer.observe(frame, route=route, timestamp=context.wall_clock())
        except RunAborted, RunInterrupted:
            raise
        except AppLoggedOut:
            raise
        except Exception as inner:
            log.warning('%s', _event('roster_observe_failed', detail=f'{type(inner).__name__}: {inner}'))
            return None


def _pass_restart_reason(
    roster: Roster | None,
    observation: RosterObservation | None,
) -> str | None:
    """Name why a finished pass should re-fire the shortcut, or return ``None``.

    A normal pass that simply found no work is complete. An unreadable or
    unknown surface is not evidence that the day is empty, and an allowed row
    with no action is a stuck surface rather than a clean zero, so both restart
    from the shortcut before the night may end.
    """
    if roster is None:
        return 'the roster was not read'
    if observation is None:
        return 'the task surface has not been read since the last attempt'
    if observation.cap_reached:
        return 'the roster observation cap was reached before a fresh read'
    if observation.failed:
        return f'the re-enumerated surface could not be read: {observation.error}'
    if roster.surface_variant is Surface.UNKNOWN:
        return 'the task surface is unknown'
    if roster.surface_variant is Surface.EMPTY_BOOST:
        return 'the Coins boost page is the documented load fault'
    if roster.scroll_surface_unconfirmed or roster.scroll_start_unconfirmed or roster.scroll_surface_lost:
        return f'surface_lost: the Coins boost list was not read from a confirmed surface ({roster.warning})'
    if not roster.entries and roster.unreadable_count:
        # A frame with only unreadable action rows is not an empty day. Restart
        # by route rather than walking a roster that proves nothing (#137).
        return (
            'surface_incomplete: the roster read was incomplete because '
            f'{roster.unreadable_count} task row(s) had no readable title'
        )
    if roster.card_structure_failures and not roster.dispatchable_entries:
        # A visible task title without its card copy is a partial render, not a
        # claimed row. Restart only when there was nothing dispatchable to do.
        return (
            'surface_incomplete: the roster read was incomplete because '
            f'{roster.card_structure_failures} task title(s) had no readable card structure'
        )
    return None


def _pass_progressed(
    dispatched: bool,
    current_dispatchable: frozenset[str],
    pass_start_dispatchable: frozenset[str],
) -> bool:
    """Whether this sweep earned another one by dispatching or revealing work."""
    return dispatched or bool(current_dispatchable - pass_start_dispatchable)


def _next_pass_bound(
    *,
    passes: int,
    max_passes: int,
    no_progress_passes: int,
    progressed: bool,
) -> tuple[str | None, int]:
    """Decide whether another sweep is allowed and update the no-progress streak.

    ``max_passes`` is the absolute ceiling. The progress rule ends a walk that
    keeps sweeping without dispatching or revealing work, so the normal bound
    follows the roster's own daily capacity rather than a fixed count (#141).
    One idle sweep is tolerated so a surface restart can recover.
    """
    if passes >= max_passes:
        return f'pass budget of {max_passes} exhausted', no_progress_passes
    idle = 0 if progressed else no_progress_passes + 1
    if idle >= MAX_NO_PROGRESS_PASSES:
        return f'pass budget stopped after {idle} consecutive no-progress pass(es)', idle
    return None, idle


def _dispatchable_identities(
    roster: Roster | None,
    state: DailyStateStore,
    *,
    blocked: set[str],
    blacklisted: Mapping[str, int],
    settled: set[str],
) -> frozenset[str]:
    """Identity set of the rows a pass could dispatch right now.

    Two sweeps' sets are compared to tell a sweep that revealed new work from
    one that merely re-read the same exhausted surface. A "revealed" row that
    could not be dispatched must not buy another sweep, so this uses the same
    eligibility predicate as :func:`_next_entry`.
    """
    if roster is None:
        return frozenset()
    return frozenset(
        _identity(entry)
        for entry in roster.entries
        if _entry_dispatchable(
            entry,
            state,
            blocked=blocked,
            blacklisted=blacklisted,
            attempted=None,
            settled=settled,
        )
    )


def _warn_task_ceiling(task_budget: TaskBudget, log: logging.Logger) -> None:
    """Name a task cap that cannot finish the catalogue's legitimate day (#166).

    The default is the catalogue's derived need, so this warning is for an
    operator who set ``AECOINS_MAX_TASKS_PER_RUN`` below it (or above the
    absolute backstop). The run still starts: the cap is a real bound, and a
    task stop names every row it left plus the derived need.
    """
    configured = task_budget.configured
    if configured is not None and configured > task_budget.ceiling:
        log.warning(
            '%s',
            _event(
                'task_budget_above_absolute_ceiling',
                max_tasks=configured,
                effective_tasks=task_budget.limit,
                derived_task_need=task_budget.need,
                absolute_ceiling=task_budget.ceiling,
                detail=(
                    f'AECOINS_MAX_TASKS_PER_RUN={configured} is above the absolute ceiling; '
                    f'the run will stop at {task_budget.limit} dispatches while the catalogue derives '
                    f'{task_budget.need} dispatch(es)'
                ),
            ),
        )
    elif configured is not None and configured < task_budget.need:
        log.warning(
            '%s',
            _event(
                'task_budget_below_daily_capacity',
                max_tasks=configured,
                recommended_tasks=task_budget.need,
                derived_task_need=task_budget.need,
                max_task_attempts=task_budget.max_task_attempts,
                absolute_ceiling=task_budget.ceiling,
                detail=(
                    f'AECOINS_MAX_TASKS_PER_RUN={configured} is below the {task_budget.need} dispatches '
                    'needed by the catalogue (sum of max_per_run times '
                    f'{task_budget.max_task_attempts} attempt(s) per round over allowed families); '
                    'a legitimate day can leave an allowed row unclaimed at this cap'
                ),
            ),
        )
    elif configured is None and task_budget.need > task_budget.ceiling:
        log.warning(
            '%s',
            _event(
                'task_budget_ceiling_below_daily_capacity',
                derived_task_need=task_budget.need,
                absolute_ceiling=task_budget.ceiling,
                detail=(
                    f'the catalogue derives {task_budget.need} dispatches but the absolute ceiling is '
                    f'{task_budget.ceiling}; the backstop will stop the walk before a legitimate worst case'
                ),
            ),
        )


def _warn_pass_ceiling(config: RunConfig, catalogue: TaskCatalogue, log: logging.Logger) -> None:
    """Name a pass ceiling that cannot finish the largest daily family (#141).

    The safe worst case is ``max_per_run * max_task_attempts``: every round can
    spend a failed attempt before a later pass succeeds, and a success resets
    the failure streak, so the retry can repeat for every round. The shipped
    maximum is twelve (six ``sponsored_items`` rounds times two attempts), which
    is also the default. The run still starts: the ceiling is a hard bound, and
    the report will say which row is still dispatchable when it stops.
    """
    largest = max(catalogue.allowed, key=lambda spec: spec.max_per_run)
    recommended = largest.max_per_run * config.max_task_attempts
    if config.max_passes >= recommended:
        return
    log.warning(
        '%s',
        _event(
            'pass_budget_below_daily_capacity',
            max_passes=config.max_passes,
            recommended_passes=recommended,
            largest_max_per_run=largest.max_per_run,
            max_task_attempts=config.max_task_attempts,
            key=largest.key,
            detail=(
                f'AECOINS_MAX_PASSES={config.max_passes} is below the {recommended} sweeps needed '
                f'for the largest family ({largest.max_per_run} rounds for {largest.key!r} times '
                f'up to {config.max_task_attempts} attempt(s) per round); a success resets the '
                'failure streak, so a retry can spend a sweep before every round and the ceiling '
                'can end a night before that family finishes'
            ),
        ),
    )


def _unbound_parse_detail(
    roster: Roster | None,
    state: DailyStateStore,
    *,
    settled: set[str],
    blocked: set[str],
    blacklisted: Mapping[str, int],
) -> str | None:
    """Name an allowed row or visible control that no card could bind.

    This is a parse failure, not an idle pass. The run must stop with a code
    rather than sweep the same unreadable sheet until the no-progress bound
    (#226). Claimed rows, exhausted families, policy-excluded categories and
    rows another layer already settled are not unfinished work.
    """
    if roster is None:
        return None
    problems: list[str] = []
    for entry in _ordered_entries(roster.entries):
        if not entry.allowed or entry.spec is None or entry.spec.category not in _EXECUTORS:
            continue
        if entry.claimed:
            continue
        identity = _identity(entry)
        if identity in settled or identity in blocked or identity in blacklisted:
            continue
        if state.count(entry.spec.key) >= entry.spec.max_per_run:
            continue
        if entry.dispatch_target is None:
            problems.append(f'{entry.title!r} was allowed but its action could not be bound')
    for action in roster.unbound_actions:
        label = action.title or action.row or action.action.text
        problems.append(f'a visible {action.action.text!r} control on {label!r} was not bound to a row')
    for card in roster.unreadable_cards:
        if not card.allowed:
            # A refused card is not work. Its unreadable structure is still
            # reported with the roster, but it cannot make the run fail.
            continue
        if card.key is not None and (card.key in settled or card.key in blocked or card.key in blacklisted):
            continue
        problems.append(f'{card.title!r} had no readable card structure')
    unique = tuple(dict.fromkeys(problems))
    return '; '.join(unique) if unique else None


def _stuck_row_reason(
    roster: Roster | None,
    state: DailyStateStore,
    *,
    settled: set[str],
    blocked: set[str],
    blacklisted: Mapping[str, int],
) -> str | None:
    """Name an allowed row a finished pass could not turn into a dispatch."""
    if roster is None:
        return None
    for entry in _ordered_entries(roster.entries):
        if not entry.allowed or entry.spec is None or entry.spec.category not in _EXECUTORS:
            continue
        if entry.claimed:
            # A claimed card is a read row with nothing to dispatch, not a
            # stuck surface. Treating it as stuck restarts the route forever.
            continue
        identity = _identity(entry)
        if identity in settled or identity in blocked or identity in blacklisted:
            continue
        if state.count(entry.spec.key) >= entry.spec.max_per_run:
            continue
        if entry.dispatch_target is None:
            return f'{entry.title!r} was allowed but had no dispatchable action'
    return None


def _restart_surface(
    context: RunContext,
    controller: Controller,
    observer: RosterObserver,
    report: RunReport,
    *,
    on_dismiss: Callable[[DismissReport], None] | None,
    reason: str,
) -> RosterObservation | None:
    """Fire the shortcut again, re-read the best task surface and report it."""
    log = context.logger if context.logger is not None else LOG
    try:
        context.navigate(SurfaceRoute.SHORTCUT)
        _guard_signed_in(context, _capture(context.capture))
    except RunAborted, RunInterrupted, AppLoggedOut:
        raise
    except Exception as exc:
        detail = f'{type(exc).__name__}: {exc}'
        _record_surface_recovery(report, reason=reason, observation=None, attempts=1, detail=detail)
        log.warning(
            '%s',
            _event('surface_restart_failed', reason=reason, outcome='still_failed', detail=detail),
        )
        return None
    observation = _observe(context, controller, observer, route=None, on_dismiss=on_dismiss)
    recovered = _readable_observation(observation)
    detail = (
        'the surface restart re-read a usable task surface'
        if recovered
        else 'the surface restart did not re-establish a usable task surface'
    )
    _record_surface_recovery(report, reason=reason, observation=observation, attempts=1, detail=detail)
    log.log(
        logging.INFO if recovered else logging.WARNING,
        '%s',
        _event(
            'surface_restart',
            reason=reason,
            route=SurfaceRoute.SHORTCUT.value,
            outcome='recovered' if recovered else 'still_failed',
        ),
    )
    return observation


def _readable_observation(observation: RosterObservation | None) -> bool:
    """Whether a restart observation is a usable, complete task-surface read."""
    if observation is None or observation.roster is None or observation.failed or observation.cap_reached:
        return False
    roster = observation.roster
    return roster.surface_variant in _RECOVERABLE_SURFACES and not roster.incomplete


def _record_surface_recovery(
    report: RunReport,
    *,
    reason: str,
    observation: RosterObservation | None,
    attempts: int,
    detail: str,
) -> None:
    """Record one shortcut restart so every reset appears in the recovery report."""
    recovered = _readable_observation(observation)
    roster = observation.roster if observation is not None else None
    report.record_recovery(
        RecoveryRecord(
            scope='surface',
            trigger=reason,
            outcome='recovered' if recovered else 'still_failed',
            detail=detail,
            attempts=attempts,
            surface=roster.surface_variant.value if roster is not None and roster.surface_variant is not None else None,
        ),
    )


def _page_did_not_load(result: EngineResult) -> bool:
    """Whether the dispatch is not evidence about the task family.

    An unrendered destination (#202) and a notification grant our own tooling
    could not obtain are both device/tooling faults, not attempts the family
    spent. The caller refunds the attempt and blocks the row for this run, so a
    later day can retry it without burning the blacklist bound.
    """
    return result.outcome == 'surface_incomplete' or result.verification in {
        PAGE_DID_NOT_LOAD,
        'grant_unavailable',
    }


def _needs_another_pass(result: EngineResult) -> bool:
    """Whether this outcome leaves the row worth dispatching in a later pass."""
    if result.completed:
        return False
    if result.outcome == 'failed':
        return result.failure is None or result.failure.retryable
    if result.outcome == 'skipped':
        return result.verification in _RETRYABLE_SKIP_VERIFICATIONS
    return False


def _blacklist_task(
    report: RunReport,
    state: DailyStateStore,
    entry: RosterEntry,
    *,
    attempts: int,
    blacklist: Mapping[str, int],
    logger: logging.Logger | None,
) -> dict[str, int]:
    """Skip one task for the rest of the night and say why in the report."""
    key = _identity(entry)
    updated = dict(blacklist)
    updated[key] = attempts
    spec = entry.spec
    if spec is not None:
        try:
            state.blacklist_task(spec.key, attempts)
        except Exception as exc:
            if logger is not None:
                logger.warning(
                    '%s',
                    _event(
                        'state_blacklist_failed',
                        key=spec.key,
                        detail=f'{type(exc).__name__}: {exc}',
                    ),
                )
    reason = f'blacklisted after {attempts} attempts'
    _skip(
        report,
        logger,
        title=entry.title,
        key=entry.key,
        category=spec.category.value if spec is not None else None,
        reason=reason,
        detail=(
            f'{entry.title!r} failed {attempts} time(s) in this night; '
            'it is skipped until the next local day so the rest of the roster continues'
        ),
    )
    return updated


def _skip(
    report: RunReport,
    logger: logging.Logger | None,
    *,
    title: str,
    key: str | None,
    category: str | None,
    reason: str,
    detail: str,
) -> None:
    """Record and log one row that was not dispatched.

    ``RunReport.skip`` collapses duplicates, so the WARNING event is emitted
    only when the row is new to this report.
    """
    if not report.skip(title, key=key, category=category, reason=reason, detail=detail):
        return
    if logger is not None:
        logger.log(
            SKIPPED_ROW_LOG_LEVEL,
            '%s',
            _event(
                'task_skipped',
                title=title,
                key=key,
                category=category,
                reason=reason,
                detail=detail,
            ),
        )


def _record_roster_diagnostics(roster: Roster, logger: logging.Logger) -> None:
    """Put a swallowed-row warning in the structured run log."""
    if roster.warning is None:
        return
    logger.log(
        logging.WARNING if roster.incomplete else logging.INFO,
        '%s',
        _event(
            'roster_incomplete' if roster.incomplete else 'roster_split_failure',
            detail=roster.warning,
            roster_count=roster.count,
            visible_action_count=roster.visible_action_count,
            unassigned_action_count=roster.unassigned_action_count,
            blocking_unassigned_action_count=roster.blocking_unassigned_action_count,
            unreadable_count=roster.unreadable_count,
            surface_unconfirmed=roster.scroll_surface_unconfirmed,
            start_unconfirmed=roster.scroll_start_unconfirmed,
            split_failures=[failure.as_dict() for failure in roster.split_failures],
        ),
    )


def _record_policy_skips(
    report: RunReport,
    roster: Roster | None,
    *,
    logger: logging.Logger | None = None,
    gate: DispatchGate | None = None,
) -> None:
    if roster is None:
        return
    for entry in roster.entries:
        if entry.denied:
            refusal = gate.refusal_for(entry) if gate is not None else None
            detail = (
                f'{refusal.code}: {refusal.reason}'
                if refusal is not None
                else (entry.reason or 'refused by the default-deny policy')
            )
            _skip(
                report,
                logger,
                title=entry.title,
                key=None,
                category=None,
                reason='policy',
                detail=detail,
            )
        elif entry.spec is not None and entry.spec.category not in _EXECUTORS:
            _skip(
                report,
                logger,
                title=entry.title,
                key=entry.key,
                category=entry.spec.category.value,
                reason='no executor',
                detail=f'{entry.spec.category.value!r} has no executor in this issue',
            )
        elif entry.claimed:
            _skip(
                report,
                logger,
                title=entry.title,
                key=entry.key,
                category=entry.spec.category.value if entry.spec is not None else None,
                reason='already claimed',
                detail='the row is already claimed on this sheet; no action is available',
            )
        elif entry.dispatch_target is None:
            _skip(
                report,
                logger,
                title=entry.title,
                key=entry.key,
                category=entry.spec.category.value if entry.spec is not None else None,
                reason='no action',
                detail='the row has no dispatchable action in this frame',
            )


def _record_unrun(
    report: RunReport,
    roster: Roster | None,
    state: DailyStateStore,
    attempted: set[str],
    *,
    status: RunStatus,
    detail: str | None,
    logger: logging.Logger | None = None,
    blacklisted: Mapping[str, int] | None = None,
    blocked: set[str] | None = None,
    settled: set[str] | None = None,
) -> None:
    """Name every row still eligible when the walk stops.

    An attempted row is not necessarily finished: a repeatable task can remain
    below its daily limit, and a retryable failure can still be pending when the
    pass bound wins. Blocked, settled and blacklisted rows are not eligible and
    keep their more specific reason. On a normally exhausted walk, attempted
    rows stay out of the ``not selected`` table as before.
    """
    if roster is None:
        return
    if status is RunStatus.BUDGET:
        if detail is not None and detail.startswith('pass budget'):
            reason, why = 'pass budget', detail
        else:
            reason, why = 'run budget', detail or 'the run budget stopped the walk'
    elif status is RunStatus.STOPPED:
        reason, why = 'stopped', detail or 'a stop was requested'
    else:
        reason, why = 'not selected', detail or 'the roster was exhausted'
    blocked = blocked or set()
    settled = settled or set()
    for entry in _ordered_entries(roster.entries):
        if not entry.allowed or entry.spec is None:
            continue
        spec = entry.spec
        if spec.category not in _EXECUTORS:
            continue
        identity = _identity(entry)
        if blacklisted is not None and identity in blacklisted:
            attempts = blacklisted[identity]
            _skip(
                report,
                logger,
                title=entry.title,
                key=spec.key,
                category=spec.category.value,
                reason=f'blacklisted after {attempts} attempts',
                detail=(
                    f'{entry.title!r} already spent {attempts} attempt(s) today; it is skipped until the next local day'
                ),
            )
            continue
        if identity in blocked or identity in settled or entry.dispatch_target is None:
            continue
        if state.count(spec.key) >= spec.max_per_run:
            if identity not in attempted:
                _skip(
                    report,
                    logger,
                    title=entry.title,
                    key=spec.key,
                    category=spec.category.value,
                    reason='daily limit',
                    detail=f'{spec.key!r} already reached its {spec.max_per_run} completion(s) today',
                )
            continue
        if identity in attempted and status not in (RunStatus.BUDGET, RunStatus.STOPPED):
            continue
        _skip(
            report,
            logger,
            title=entry.title,
            key=spec.key,
            category=spec.category.value,
            reason=reason,
            detail=why,
        )


def _roster_incomplete_without_rotation(roster: dict[str, Any] | None) -> bool:
    """Whether the roster is open for a reason other than the rotation sample."""
    if not roster:
        return False
    split_failures = cast(list[dict[str, Any]], roster.get('split_failures') or [])
    blocking_unassigned = roster.get('blocking_unassigned_action_count')
    if blocking_unassigned is None:
        # Older payloads predate the split-out count; subtract the settled
        # split orphans so an attributed withhold on a settled row is not
        # mistaken for an action that was never enumerated (#191).
        settled_orphans = sum(
            1 for failure in split_failures if not failure.get('recovered', False) and failure.get('settled', False)
        )
        blocking_unassigned = max(0, (roster.get('unassigned_action_count') or 0) - settled_orphans)
    return bool(
        roster.get('surface_variant') in {'non_app', 'rows_absent'}
        or roster.get('unreadable_count')
        or roster.get('card_structure_failures')
        or blocking_unassigned
        or roster.get('scroll_limit_reached')
        or roster.get('scroll_surface_lost')
        or roster.get('scroll_surface_unconfirmed')
        or roster.get('scroll_start_unconfirmed')
        or any(not failure.get('recovered', False) and not failure.get('settled', False) for failure in split_failures)
    )


def _night_record(
    report: RunReport,
    state: DailyStateStore,
    catalogue: TaskCatalogue,
    *,
    roster: Roster | None = None,
) -> NightRecord:
    """Decide what a finished roster walk leaves for the rest of the day (#97).

    A night is ``exhausted`` when nothing dispatched is worth retrying: every
    row completed or was skipped/refused (policy, daily limit, the app reporting
    it unavailable), and no claimable row's final dispatch ended ``failed``. A
    failed row is still unclaimed work for a later run while its daily limit has
    room; a row that failed and then completed, or whose card already reached its
    limit, is not unfinished work (#143).

    Any unresolved failure keeps the day open even when another row completed:
    the failed row is still unclaimed work, and the operator most needs the
    daemon to try it while asleep. A dormant family is not unfinished work, but
    it is recorded on the night so the day state names what it relied on (#161).
    """
    completed = sum(1 for task in report.tasks if task.completed)
    retryable = len(_claimable_task_failures(report, state, catalogue))
    roster_incomplete = bool(report.roster and report.roster.get('incomplete', False))
    rotation = cast(dict[str, Any], (report.roster or {}).get('rotation') or {})
    bound_mid_growth = bool(roster is not None and roster.rotation_growing_at_bound) or bool(
        rotation.get('growing_at_bound')
    )
    if bound_mid_growth:
        # A backstop that cut a growing union short is not the same evidence as a
        # read that could not be trusted: the sheet was readable, sampling just
        # ran out. Name it separately so the operator can raise the time budget
        # rather than chasing an unreadable surface (#177).
        outcome = NightOutcome.SAMPLE_BOUND_MID_GROWTH
    elif roster_incomplete:
        outcome = NightOutcome.INCOMPLETE_ROSTER
    elif retryable or report.blacklist:
        # A blacklisted task is an exhausted attempt bound, not proof that the
        # day is finished. Keep the day open so the next local day's fresh
        # blacklist can try it again.
        outcome = NightOutcome.RETRYABLE_FAILURES
        retryable = max(retryable, len(report.blacklist))
    else:
        outcome = NightOutcome.EXHAUSTED
    return NightRecord(
        outcome=outcome,
        dispatched=len(report.tasks),
        completed=completed,
        retryable_failures=retryable,
        dormant_families=() if roster is None else roster.dormant_families,
    )


def _final_task_records(tasks: Iterable[TaskRecord]) -> list[TaskRecord]:
    """The last dispatch of each task identity, in first-dispatch order.

    A row can be dispatched more than once in one night: a safe retry after a
    no-tap failure, or a repeatable task below its daily limit. Only the last
    dispatch says whether that row ended completed or failed.
    """
    latest: dict[str, TaskRecord] = {}
    for task in tasks:
        latest[task.key or task.title.casefold()] = task
    return list(latest.values())


def _claimable_task_failures(
    report: RunReport,
    state: DailyStateStore,
    catalogue: TaskCatalogue,
) -> list[TaskRecord]:
    """Final failed or unrendered rows that still have room under their daily limit.

    A failed dispatch is not always unclaimed work: the search executor can
    record both rounds and then fail only on its return route. When the card is
    already at ``max_per_run``, the day has accounted for it and the failure must
    not keep the night open or be described as claimable (#143).

    A ``surface_incomplete`` row spent no attempt, but the family is still
    unclaimed: the page never rendered, so the night must stay open for a later
    run instead of recording the day complete (#202).

    A combined sign-in dispatch owns two independent claims, so it is only
    exhausted when both keys have reached their limit. A state read failure is
    treated as claimable: hiding a failed row behind an unreadable counter is the
    same defect this check exists to prevent.
    """
    failures: list[TaskRecord] = []
    for task in _final_task_records(report.tasks):
        if task.outcome not in {'failed', 'surface_incomplete'}:
            continue
        keys = _SIGNIN_KEYS if task.key in _SIGNIN_KEYS else {task.key}
        specs = [candidate for candidate in catalogue.allowed if candidate.key in keys]
        if not specs:
            # An inferred timed family is not in the catalogue. A failed
            # dispatch of it is still unclaimed work, not an exhausted day.
            failures.append(task)
            continue
        exhausted = True
        for spec in specs:
            count = _daily_count(state, spec.key)
            if count is None or count < spec.max_per_run:
                exhausted = False
                break
        if not exhausted:
            failures.append(task)
    return failures


def _daily_count(state: DailyStateStore, key: str) -> int | None:
    """Read a daily completion count without letting a state fault escape finalisation."""
    try:
        return state.count(key)
    except Exception as exc:
        LOG.warning(
            '%s',
            _event('state_claimability_failed', key=key, detail=f'{type(exc).__name__}: {exc}'),
        )
        return None


def _settled_family_keys(
    state: DailyStateStore,
    catalogue: TaskCatalogue,
) -> tuple[str, ...]:
    """Families the day state or policy has already settled (#171).

    A family cannot dispatch again today when its daily limit is reached, it is
    blacklisted, the catalogue refuses it, or no executor owns its category.
    These identities let a card-structure failure be reconciled against the day
    state exactly as #155 reconciles it against another sampled row. A state
    read failure leaves that family unsettled, so an unknown card still keeps
    the night open.
    """
    settled: list[str] = list(catalogue.denied_keys)
    for spec in catalogue.allowed:
        if spec.category not in _EXECUTORS:
            settled.append(spec.key)
            continue
        count = _daily_count(state, spec.key)
        if count is not None and count >= spec.max_per_run:
            settled.append(spec.key)
    try:
        blacklist = state.snapshot().blacklist
    except Exception as exc:
        LOG.warning(
            '%s',
            _event('state_blacklist_read_failed', detail=f'{type(exc).__name__}: {exc}'),
        )
    else:
        settled.extend(blacklist)
    return tuple(dict.fromkeys(settled))


def _with_settled_families(
    roster: Roster,
    state: DailyStateStore,
    catalogue: TaskCatalogue,
) -> Roster:
    """Reconcile a roster's card failures against the day state (#171).

    A family the sheet draws as claimed is settled for today even when the store
    write that records it fails: the night's view must still trust the device's
    badge over its own bookkeeping (#193). The claimed identities are therefore
    added directly, alongside the day-state identities.
    """
    claimed = tuple(
        entry.key
        for entry in roster.allowed_entries
        if entry.key is not None and entry.claimed and entry.key in roster.confirmed_claims
    )
    settled = tuple(dict.fromkeys((*roster.settled_families, *claimed, *_settled_family_keys(state, catalogue))))
    if settled == roster.settled_families:
        return roster
    return replace(roster, settled_families=settled)


def _live_action_keys(roster: Roster | None) -> set[str]:
    """Families a sample offered with a live dispatch target (#195)."""
    if roster is None:
        return set()
    return {
        entry.key for entry in roster.allowed_entries if entry.key is not None and entry.dispatch_target is not None
    }


def _reconcile_claimed_families(
    roster: Roster | None,
    state: DailyStateStore,
    catalogue: TaskCatalogue,
    logger: logging.Logger,
    *,
    live_keys: Collection[str] = (),
    sample: int | None = None,
) -> tuple[str, ...]:
    """Trust a claimed badge on the sheet over the collector's own count (#193).

    A row the app draws as already claimed is device evidence that the family is
    done for today. The collector may have undercounted because a supervisor
    claimed the row directly, a state file was lost, or a backup was restored.
    Raising the stored count to the catalogue's daily bound settles the family
    everywhere the day state is consulted, including later runs after the row
    has disappeared. The target is the daily bound, not the card's ``N/M`` badge:
    a claimed card has no action, so the family is exhausted for today even when
    the badge reading is lower. The stored count is only ever raised by this
    path: a higher local count still outranks a lower device reading, and a
    family the state marks complete is never re-dispatched because the sheet
    stopped showing it.

    A live action outranks a settlement (#195). ``live_keys`` is every family any
    settled sample of this pass offered with a dispatch target; a mid-render card
    read as claimed in one sample therefore cannot raise a family that a later
    (or earlier) sample proved claimable. A raise this process already made from
    the sheet is withdrawn when a live action refutes it, before anything else
    reads the count.
    """
    if roster is None:
        return ()
    live = set(live_keys)
    live.update(_live_action_keys(roster))
    is_settlement = getattr(state, 'is_sheet_settlement', None)
    if is_settlement is not None:
        for key in sorted(live):
            if not is_settlement(key):
                continue
            try:
                restored = state.withdraw_reconciled_completion(key)
            except Exception as exc:
                logger.warning(
                    '%s',
                    _event(
                        'state_settlement_withdraw_failed',
                        key=key,
                        detail=f'{type(exc).__name__}: {exc}',
                    ),
                )
                continue
            logger.warning(
                '%s',
                _event(
                    'family_settlement_withdrawn',
                    key=key,
                    restored_count=restored,
                    sample=sample,
                    evidence='a live action in a settled sample refuted the claimed card',
                ),
            )
    reconciled: list[str] = []
    for entry in roster.allowed_entries:
        spec = entry.spec
        if not entry.claimed or spec is None or spec.category not in _EXECUTORS or spec.key in live:
            continue
        count = _daily_count(state, spec.key)
        if count is None or count >= spec.max_per_run:
            continue
        try:
            updated = state.reconcile_completion(spec.key, spec.max_per_run)
        except Exception as exc:
            logger.warning(
                '%s',
                _event(
                    'state_reconcile_failed',
                    key=spec.key,
                    detail=f'{type(exc).__name__}: {exc}',
                ),
            )
            continue
        if updated <= count:
            continue
        reconciled.append(spec.key)
        logger.info(
            '%s',
            _event(
                'family_reconciled_from_sheet',
                key=spec.key,
                title=entry.title,
                previous_count=count,
                reconciled_count=updated,
                daily_limit=spec.max_per_run,
                evidence='claimed badge on the sheet',
            ),
        )
    return tuple(dict.fromkeys(reconciled))


def _withdraw_refuted_settlements(
    reconciled: set[str],
    live_keys: Collection[str],
    state: DailyStateStore,
    logger: logging.Logger,
    *,
    sample: int | None = None,
) -> tuple[str, ...]:
    """Correct a sheet settlement that a live action in this pass refuted (#195).

    The count is only raised by :func:`_reconcile_claimed_families`, so this
    undoes exactly that raise and reports the refuting sample by name. A family
    that actually recorded a completion is no longer a sheet settlement and is
    left alone.
    """
    withdrawn: list[str] = []
    is_settlement = getattr(state, 'is_sheet_settlement', None)
    for key in sorted(reconciled & set(live_keys)):
        if is_settlement is not None and not is_settlement(key):
            # Already corrected by the reconcile call (or replaced by a real
            # completion); it is no longer a settlement to withdraw.
            reconciled.discard(key)
            continue
        try:
            restored = state.withdraw_reconciled_completion(key)
        except AttributeError:  # pragma: no cover - custom test double without the correction
            continue
        except Exception as exc:
            logger.warning(
                '%s',
                _event(
                    'state_settlement_withdraw_failed',
                    key=key,
                    detail=f'{type(exc).__name__}: {exc}',
                ),
            )
            continue
        reconciled.discard(key)
        withdrawn.append(key)
        logger.warning(
            '%s',
            _event(
                'family_settlement_withdrawn',
                key=key,
                restored_count=restored,
                sample=sample,
                evidence='a live action in a later settled sample refuted the claimed card',
            ),
        )
    return tuple(withdrawn)


def _no_more_rounds_keys(
    roster: Roster,
    catalogue: TaskCatalogue,
    state: DailyStateStore,
    blacklisted: Mapping[str, int],
    *,
    complete_enumeration: bool,
) -> tuple[str, ...]:
    """Families a complete sheet proves offered no further round today (#181).

    A repeatable family can complete a round and then be withdrawn from the
    sheet while its catalogue ``max_per_run`` still has room. Only a complete,
    bottomed-out enumeration may draw that conclusion: the same absence from a
    partial read is unknown and keeps the family unread. The day's limit is what
    the sheet actually offered (the completion count), not the static bound.
    """
    if not complete_enumeration:
        return ()
    seen = {entry.key for entry in roster.allowed_entries if entry.key is not None}
    exhausted: list[str] = []
    for spec in catalogue.allowed:
        if spec.category not in _EXECUTORS or spec.key in blacklisted or spec.key in seen:
            continue
        count = _daily_count(state, spec.key)
        if count is not None and 0 < count < spec.max_per_run:
            exhausted.append(spec.key)
    return tuple(exhausted)


def _offered_unclaimed_keys(
    roster: Roster | None,
    catalogue: TaskCatalogue,
    state: DailyStateStore,
    blacklisted: Mapping[str, int],
    *,
    live_keys: Collection[str] = (),
) -> tuple[str, ...]:
    """Claimable families the sheet still offered with a live GO (#181).

    This is the opposite of a withdrawn round: the app was still offering work
    and the walk did not complete it (a budget or pass stop, a retryable
    failure, or a blacklist). It is reported separately from a family that
    stopped offering rounds and from one no read has ever shown.

    ``live_keys`` carries families any settled sample of this pass offered with
    a dispatch target. ``roster`` may be the latest sample, which can have
    rotated to an actionless card after the live action; the merged evidence
    still counts as an offer (#195).

    A live action also refutes a count the sheet itself raised in this pass
    (#195). That settlement is not a recorded completion, so the family stays
    offered even while the stored count still reads at its daily limit; the
    engine withdraws it separately for later passes.
    """
    if roster is None:
        return ()
    offered = {
        entry.key for entry in roster.allowed_entries if entry.key is not None and entry.dispatch_target is not None
    }
    offered.update(live_keys)
    keys: list[str] = []
    for spec in catalogue.allowed:
        if spec.category not in _EXECUTORS or spec.key in blacklisted or spec.key not in offered:
            continue
        count = _daily_count(state, spec.key)
        refuted_settlement = bool(getattr(state, 'is_sheet_settlement', lambda _key: False)(spec.key))
        if (count is not None and count < spec.max_per_run) or refuted_settlement:
            keys.append(spec.key)
    return tuple(keys)


def _claimable_coverage_keys(
    catalogue: TaskCatalogue,
    state: DailyStateStore,
    blacklisted: Mapping[str, int],
    store: FamilyObservationStore,
    logger: logging.Logger,
    *,
    roster: Roster | None = None,
    complete_enumeration: bool = False,
) -> tuple[str, ...]:
    """Families the readable union must cover before sampling can stop (#165).

    A family already at its daily limit, blacklisted for the day, without an
    executor, or already dormant under #161 is legitimately settled: its absence
    is expected rather than evidence of a missed sample. Everything else is
    claimable today and therefore part of the coverage target.

    A family with a completion today that is absent from a complete, bottomed-out
    sheet is also settled (#181): the sheet offered one round and then stopped,
    so the day's derived limit is what the sheet actually offered, not the static
    ``max_per_run``. A partial read never reaches this branch and a family never
    seen at all stays in the target.
    """
    no_more_rounds = (
        _no_more_rounds_keys(
            roster,
            catalogue,
            state,
            blacklisted,
            complete_enumeration=complete_enumeration,
        )
        if roster is not None
        else ()
    )
    candidates: list[str] = []
    for spec in catalogue.allowed:
        if spec.category not in _EXECUTORS or spec.key in blacklisted:
            continue
        count = _daily_count(state, spec.key)
        if count is not None and count >= spec.max_per_run:
            continue
        if spec.key in no_more_rounds:
            # A partially completed family that a complete sheet no longer
            # offers has exhausted the rounds the app is giving today.
            continue
        candidates.append(spec.key)
    try:
        evidence = store.peek(candidates)
    except Exception as exc:
        logger.warning(
            '%s',
            _event('family_coverage_check_failed', detail=f'{type(exc).__name__}: {exc}'),
        )
        dormant: set[str] = set()
    else:
        dormant = {family.key for family in evidence if family.dormant}
    return tuple(key for key in candidates if key not in dormant)


def _due_probe_keys(
    store: FamilyObservationStore,
    catalogue: TaskCatalogue,
    day: date,
    logger: logging.Logger,
) -> tuple[str, ...]:
    """Dormant families whose periodic extra sample is due, if the ledger reads."""
    keys = tuple(spec.key for spec in catalogue.allowed if spec.category in _EXECUTORS)
    try:
        return store.due_for_probe(keys, day)
    except Exception as exc:
        logger.warning(
            '%s',
            _event('family_probe_check_failed', detail=f'{type(exc).__name__}: {exc}'),
        )
        return ()


def _family_rotation(
    roster: Roster,
    catalogue: TaskCatalogue,
    state: DailyStateStore,
    blacklisted: Mapping[str, int],
    store: FamilyObservationStore,
    *,
    day: date,
    samples: int,
    dormancy_days: int,
    retry_days: int,
    probed: Collection[str],
    trustworthy: bool,
    no_more_rounds: Collection[str] = (),
    live_action_keys: Collection[str] = (),
    logger: logging.Logger,
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[FamilyEvidence, ...], tuple[FamilyEvidence, ...]]:
    """Split unseen catalogue families into unread, claimed and not offered.

    The sheet rotates, so a family absent from the union of every readable sample
    is not automatically "unread". This function keeps the cross-day evidence:

    * ``unread`` — no complete absence streak yet, so the read may have missed
      the family behind another rotation. It keeps the night open (#149).
    * ``already claimed`` — the day state already reached the family's daily
      limit, so its absence is expected.
    * ``no more rounds`` — the family completed a round today and a complete
      enumeration no longer offers it, so the day's rounds are over (#181).
    * ``not offered`` — the family crossed :data:`family_dormancy_days`
      consecutive complete days without a sighting. It no longer blocks
      completion, but it is named with its streak and sample count. A dormant
      family also gets one explicit extra sample on the ``retry_days`` cadence,
      so a returning row is still caught even if the ordinary samples miss it
      (#161).

    A family in ``live_action_keys`` was offered with a live action somewhere in
    this run, so it is never reported as already claimed just because a count
    (possibly a withdrawn sheet settlement) reached its limit (#195).

    A read with a lost surface or unreadable rows is *not* evidence of absence:
    ``trustworthy`` is false and the stored streak is left untouched, so the bad
    read keeps the night open without manufacturing dormancy.
    """
    seen = {entry.key for entry in roster.allowed_entries if entry.key is not None}
    unclaimed: list[str] = []
    claimed: list[str] = []
    tracked: list[str] = []
    for spec in catalogue.allowed:
        if spec.category not in _EXECUTORS:
            continue
        seen_key = spec.key in seen
        if spec.key in blacklisted:
            # A blacklisted family is not absence evidence, but a sighting is
            # still positive evidence and must be able to clear dormancy.
            if seen_key:
                tracked.append(spec.key)
            continue
        count = _daily_count(state, spec.key)
        if count is not None and count >= spec.max_per_run:
            # A family the same run saw with a live action is not "absent and
            # claimed": live device evidence outranks the stored settlement
            # (#195). It is reported as offered_unclaimed instead.
            if spec.key not in live_action_keys:
                claimed.append(spec.key)
            # A sighting still clears stale dormancy even when the card was
            # claimed earlier in the day.
            if seen_key:
                tracked.append(spec.key)
            continue
        if spec.key in no_more_rounds:
            # The family completed today and a complete enumeration no longer
            # offers it. Its absence is the expected end of the day's rounds,
            # not absence evidence to advance dormancy (#181).
            continue
        unclaimed.append(spec.key)
        tracked.append(spec.key)

    missing_tracked = tuple(key for key in tracked if key not in seen)
    seen_tracked = tuple(key for key in tracked if key in seen)
    try:
        observations: tuple[FamilyEvidence, ...]
        if trustworthy:
            observations = store.observe(
                day=day,
                keys=tracked,
                seen=seen,
                samples=samples,
                dormancy_days=dormancy_days,
                retry_days=retry_days,
                probed=probed,
            )
        else:
            # A sighting is positive evidence even when another row made the
            # read incomplete, so clear dormancy for what was seen. A miss is
            # not evidence in this pass, so only peek at the missing families.
            sightings = (
                store.observe(
                    day=day,
                    keys=seen_tracked,
                    seen=seen,
                    samples=samples,
                    dormancy_days=dormancy_days,
                    retry_days=retry_days,
                    probed=probed,
                )
                if seen_tracked
                else ()
            )
            observations = tuple(sightings) + store.peek(missing_tracked)
    except Exception as exc:
        # Evidence storage is an artifact, not the task surface. A failed read
        # or write must not turn an unknown family into a missing one, so fall
        # back to the #149 rule: every unseen claimable family stays unread.
        logger.warning(
            '%s',
            _event(
                'family_observation_failed',
                detail=f'{type(exc).__name__}: {exc}',
            ),
        )
        observations = ()
    by_key = {evidence.key: evidence for evidence in observations}

    unread: list[str] = []
    not_offered: list[FamilyEvidence] = []
    for key in unclaimed:
        if key in seen:
            continue
        evidence = by_key.get(key, FamilyEvidence(key=key))
        if evidence.dormant:
            not_offered.append(evidence)
        else:
            unread.append(key)

    if not_offered:
        logger.info(
            '%s',
            _event(
                'families_not_offered',
                families=[evidence.as_dict() for evidence in not_offered],
                samples=samples,
                trustworthy=trustworthy,
            ),
        )
    for evidence in not_offered:
        if evidence.probe_due:
            logger.info(
                '%s',
                _event(
                    'family_probe_due',
                    key=evidence.key,
                    missed_days=evidence.missed_days,
                    samples=evidence.samples,
                    next_probe=None if evidence.next_probe is None else evidence.next_probe.isoformat(),
                ),
            )

    dormant = tuple(evidence for evidence in observations if evidence.dormant)
    return tuple(unread), tuple(claimed), tuple(not_offered), dormant


def _incomplete_run_detail(
    report: RunReport,
    state: DailyStateStore,
    catalogue: TaskCatalogue,
) -> str | None:
    """Name the allowed rows that make a finished walk an incomplete night.

    A failed row carries its taxonomy code and executor detail, so the report
    and the notification say which task failed and why. A row blacklisted in an
    earlier run is named by key and attempt count. Policy-excluded rows never
    enter either list, so exclusion remains a successful day; a failed row whose
    daily card is already exhausted is likewise not unfinished work (#143).
    """
    failed = _claimable_task_failures(report, state, catalogue)
    named = [f'{task.title!r} ({task.code or "failed"}: {task.detail})' for task in failed]
    failed_keys = {task.key or task.title.casefold() for task in failed}
    named.extend(
        f'{key!r} (blacklisted after {attempts} attempt(s))'
        for key, attempts in sorted(report.blacklist.items())
        if key not in failed_keys
    )
    if not named:
        return None
    count = len(named)
    noun = 'task' if count == 1 else 'tasks'
    return f'{count} allowed {noun} did not complete and remain claimable: ' + '; '.join(named)


def _selection_key(entry: RosterEntry) -> tuple[int, str, str, str]:
    """Order one roster row by policy, never by its position in the frame."""
    spec = entry.spec
    if spec is None:
        return (len(_CATEGORY_COST), '', entry.title.casefold(), (entry.subtitle or '').casefold())
    return (
        _CATEGORY_COST.get(spec.category, len(_CATEGORY_COST)),
        spec.key,
        entry.title.casefold(),
        (entry.subtitle or '').casefold(),
    )


def _ordered_entries(entries: Iterable[RosterEntry]) -> list[RosterEntry]:
    """Rank rows for selection without changing the roster's recorded order."""
    return sorted(entries, key=_selection_key)


def _entry_dispatchable(
    entry: RosterEntry,
    state: DailyStateStore,
    *,
    blocked: set[str],
    blacklisted: Mapping[str, int] | None,
    attempted: set[str] | None,
    settled: set[str] | None,
) -> bool:
    """Whether one row may be dispatched under the current pass's bounds."""
    if not entry.allowed or entry.spec is None or entry.dispatch_target is None:
        return False
    if entry.spec.category not in _EXECUTORS:
        return False
    identity = _identity(entry)
    if identity in blocked:
        return False
    if blacklisted is not None and identity in blacklisted:
        return False
    if attempted is not None and identity in attempted:
        return False
    if settled is not None and identity in settled:
        return False
    return state.count(entry.spec.key) < entry.spec.max_per_run


def _next_entry(
    roster: Roster,
    state: DailyStateStore,
    blocked: set[str],
    *,
    blacklisted: Mapping[str, int] | None = None,
    attempted: set[str] | None = None,
    settled: set[str] | None = None,
) -> RosterEntry | None:
    """Return the next dispatching row in explicit cost order.

    The roster is a description of a frame, so its order is reading order and is
    not stable between runs (rows rotate in place; a scrolled list will grow and
    reorder). Selection therefore sorts the eligible rows with
    :func:`_selection_key`: category cost first, then catalogue key, then the
    case-folded title and subtitle. Two runs over the same set of rows make the
    same choice even when OCR enumerated them in a different order.
    """
    for entry in _ordered_entries(roster.entries):
        if _entry_dispatchable(
            entry,
            state,
            blocked=blocked,
            blacklisted=blacklisted,
            attempted=attempted,
            settled=settled,
        ):
            return entry
    return None


def _popup_recorder(report: RunReport) -> Callable[[DismissReport], None]:
    def record(dismissal: DismissReport) -> None:
        report.record_popups(dismissal.closed)

    return record


def _observe_balance(context: RunContext, balance: float | None, log: logging.Logger) -> None:
    """Persist a verified coin-page reading without making a balance write fail the run.

    ``None`` means this attempt could not read the balance. The store keeps a
    previously verified value rather than inventing or erasing one (#94).
    """
    try:
        context.state.observe_balance(balance)
    except Exception as exc:
        log.warning('%s', _event('state_balance_failed', detail=f'{type(exc).__name__}: {exc}'))


def _record_balance_before(
    context: RunContext,
    controller: Controller,
    report: RunReport,
    artifacts: ArtifactStore,
    frame: Snapshot,
    log: logging.Logger,
    on_dismiss: Callable[[DismissReport], None] | None = None,
) -> None:
    """Prove the coin page before recording the balance the run started from.

    A cold start lands on the home feed. A number read there is not a coin
    balance, so the run leaves ``balance_before`` unknown (and says why) rather
    than computing a delta from the wrong screen.
    """
    try:
        result = return_to_coins_page(
            controller,
            context.capture,
            context.corpus,
            context.navigate,
            snapshot=frame,
            templates=context.templates,
            route=SurfaceRoute.SHORTCUT,
            settle=context.config.settle_seconds,
            clock=context.clock,
            sleep=context.sleep,
            logger=log,
            on_dismiss=on_dismiss,
        )
    except RunAborted, RunInterrupted:
        raise
    except AppLoggedOut:
        raise
    except Exception as exc:
        report.balance_note = f'coins page not proven before the first task: {type(exc).__name__}: {exc}'
        log.warning('%s', _event('balance_before_unavailable', detail=report.balance_note))
        return
    if result.snapshot is not None:
        _guard_signed_in(context, result.snapshot)
    if not result.returned or result.snapshot is None or not _on_coin_page(result.snapshot):
        report.balance_note = 'coins page not proven before the first task; balance before is unknown'
        log.warning('%s', _event('balance_before_unavailable', detail=report.balance_note))
        return
    recorded = _record_frame(report, artifacts, result.snapshot, 'balance-before', log)
    report.balance_before = read_coin_balance(recorded)
    if context.safety is not None:
        context.safety.expect_balance(report.balance_before)
    _observe_balance(context, report.balance_before, log)
    if report.balance_before is None:
        report.balance_note = 'the coins page did not render a readable balance before the first task'


def _claimable_family_keys(
    catalogue: TaskCatalogue,
    state: DailyStateStore,
    blacklisted: Mapping[str, int],
) -> tuple[str, ...]:
    """Catalogue families that still have room today and can be dispatched."""
    keys: list[str] = []
    for spec in catalogue.allowed:
        if spec.category not in _EXECUTORS or spec.key in blacklisted:
            continue
        count = _daily_count(state, spec.key)
        if count is None or count < spec.max_per_run:
            keys.append(spec.key)
    return tuple(keys)


def _badge_roster(frame: Snapshot, catalogue: TaskCatalogue) -> Roster | None:
    """Read the badge/claim shape of one frame without navigating anywhere."""
    try:
        return enumerate_roster(frame, catalogue, route=DiscoveryRoute.INLINE)
    except Exception:
        return None


def _claimed_keys(roster: Roster | None) -> frozenset[str]:
    """Families this frame shows as already claimed."""
    if roster is None:
        return frozenset()
    return frozenset(entry.key for entry in roster.allowed_entries if entry.key is not None and entry.claimed)


def _visible_keys(roster: Roster | None) -> frozenset[str]:
    """Allowed families visibly present in this frame."""
    if roster is None:
        return frozenset()
    return frozenset(entry.key for entry in roster.allowed_entries if entry.key is not None)


def _day_refresh_evidence(
    before: Snapshot,
    reset: ResetResult,
    previous: DailySnapshot | None,
    catalogue: TaskCatalogue,
) -> tuple[str, ...]:
    """Collect the cheap evidence that a day-boundary reload replaced the frame (#178).

    Badge evidence is a concrete claimed -> unclaimed transition on a family
    that is visible in the after frame. A family missing from this rotation, a
    denied row or an unreadable after-read is not evidence, because it makes no
    statement about whether the visible badges changed.
    """
    evidence: list[str] = []
    if ScreenState.LOADING.value in reset.history:
        evidence.append('loading frame')
    after = reset.snapshot
    if after is None:
        return tuple(evidence)
    before_balance = read_coin_balance(before) if _on_coin_page(before) else None
    after_balance = read_coin_balance(after) if _on_coin_page(after) else None
    if before_balance is not None and after_balance is not None and before_balance != after_balance:
        evidence.append(f'balance {before_balance:g} -> {after_balance:g}')
    after_roster = _badge_roster(after, catalogue)
    if after_roster is None:
        return tuple(evidence)
    visible = _visible_keys(after_roster)
    after_claimed = _claimed_keys(after_roster)
    before_claimed = _claimed_keys(_badge_roster(before, catalogue))
    cleared = sorted((visible & before_claimed) - after_claimed)
    if cleared:
        evidence.append('claimed badge cleared on ' + ', '.join(repr(key) for key in cleared))
    if previous is not None:
        limits = {spec.key: spec.max_per_run for spec in catalogue.allowed}
        previous_done = frozenset(
            key for key, count in previous.completions.items() if key in limits and count >= limits[key]
        )
        cleared_yesterday = sorted((visible & previous_done) - after_claimed)
        if cleared_yesterday:
            evidence.append(
                "badge set differs from yesterday's completions on "
                + ', '.join(repr(key) for key in cleared_yesterday),
            )
    return tuple(evidence)


def _record_day_refresh(
    report: RunReport,
    log: logging.Logger,
    result: DayRefreshResult,
    *,
    trigger: str,
) -> None:
    """Put the day-boundary decision and its proof in the report and event log."""
    report.record_recovery(
        RecoveryRecord(
            scope='day_boundary',
            trigger=trigger,
            outcome='recovered' if result.proved else 'still_failed',
            detail=result.detail,
            attempts=result.attempts,
            surface=result.surface,
        ),
    )
    log.log(
        logging.INFO if result.proved else logging.WARNING,
        '%s',
        _event(
            'day_refresh',
            trigger=trigger,
            outcome='recovered' if result.proved else 'still_failed',
            proved=result.proved,
            evidence=result.evidence,
            attempts=result.attempts,
            cold_start=result.cold_start,
            detail=result.detail,
        ),
    )


def _refresh_day_boundary(
    context: RunContext,
    controller: Controller,
    report: RunReport,
    frame: Snapshot,
    log: logging.Logger,
    *,
    trigger: str,
    on_dismiss: Callable[[DismissReport], None] | None = None,
) -> tuple[Snapshot, DayRefreshResult]:
    """Force the measured reload and prove the frame before the first roster read (#178).

    The shortcut deep link is tried first. When it does not change the frame,
    the optional cold start discards the process and the deep link is fired
    again. A frame is only treated as today's when a loading frame, a changed
    balance or a changed/different badge set proves the reload happened. Without
    such evidence the result is ``proved=False`` and the caller must not accept
    an all-claimed frame as an empty day.
    """
    local_day = context.wall_clock().astimezone(context.config.timezone).date()
    try:
        previous = context.state.read_day(local_day - timedelta(days=1))
    except Exception as exc:
        log.warning('%s', _event('day_refresh_history_failed', detail=f'{type(exc).__name__}: {exc}'))
        previous = None
    before_balance = read_coin_balance(frame) if _on_coin_page(frame) else None
    reset = _reset_to_known_good(
        context,
        controller,
        trigger=trigger,
        on_dismiss=on_dismiss,
        snapshot=frame,
        force_reentry=True,
    )
    attempts = reset.attempts
    evidence = _day_refresh_evidence(frame, reset, previous, context.catalogue)
    cold_used = False
    cold_error: str | None = None
    if not evidence and context.cold_start is not None:
        try:
            context.cold_start()
        except RunAborted, RunInterrupted:
            raise
        except Exception as exc:
            if _is_abort_run_failure(exc):
                raise
            cold_error = f'{type(exc).__name__}: {exc}'
        else:
            cold_used = True
            cold_reset = _reset_to_known_good(
                context,
                controller,
                trigger=f'{trigger}:cold_start',
                on_dismiss=on_dismiss,
                snapshot=None,
                force_reentry=True,
            )
            attempts += cold_reset.attempts
            cold_evidence = _day_refresh_evidence(frame, cold_reset, previous, context.catalogue)
            if cold_evidence:
                reset = cold_reset
                evidence = cold_evidence
            elif not reset.recovered:
                reset = cold_reset

    after = reset.snapshot if reset.snapshot is not None else frame
    after_balance = read_coin_balance(after) if _on_coin_page(after) else None
    surface = classify_surface(after).value
    if evidence:
        detail = f'the day-boundary reload was proved after {attempts} shortcut attempt(s) by ' + ', '.join(evidence)
        if cold_used:
            detail = f'{detail} (after a cold start)'
    else:
        detail = (
            'the day-boundary reload could not be proved after '
            f'{attempts} shortcut attempt(s): no loading frame, balance change or badge change appeared'
        )
        if cold_used:
            detail = f'{detail} (a cold start was tried)'
        if cold_error is not None:
            detail = f'{detail}; cold start failed: {cold_error}'
    result = DayRefreshResult(
        attempted=True,
        proved=bool(evidence),
        evidence=', '.join(evidence) if evidence else None,
        detail=detail,
        attempts=attempts,
        cold_start=cold_used,
        before_balance=before_balance,
        after_balance=after_balance,
        surface=surface,
        snapshot=after,
    )
    _record_day_refresh(report, log, result, trigger=trigger)
    if not reset.recovered:
        raise _reset_abort(context, trigger=trigger, reset=reset)
    return after, result


def _with_day_refresh(
    roster: Roster,
    result: DayRefreshResult | None,
    *,
    blocked: bool = False,
) -> Roster:
    """Carry the day-boundary decision on the roster the report renders."""
    if result is None and not blocked:
        return roster
    return replace(
        roster,
        day_refresh_proved=None if result is None else result.proved,
        day_refresh_evidence=None if result is None else result.evidence,
        day_refresh_detail=None if result is None else result.detail,
        day_refresh_blocked=blocked,
    )


def _empty_day_contradiction(
    roster: Roster,
    state: DailyStateStore,
    catalogue: TaskCatalogue,
) -> bool:
    """Whether a no-work frame contradicts an empty, claimable day (#178)."""
    if not roster.entries:
        return False
    try:
        current = state.snapshot()
    except Exception:
        return False
    if current.run_count != 0 or current.completions:
        return False
    if not _claimable_family_keys(catalogue, state, current.blacklist):
        return False
    return not any(
        _entry_dispatchable(
            entry,
            state,
            blocked=set(),
            blacklisted=current.blacklist,
            attempted=None,
            settled=set(),
        )
        for entry in roster.entries
    )


def _normalise_start(
    context: RunContext,
    controller: Controller,
    report: RunReport,
    frame: Snapshot,
    log: logging.Logger,
    *,
    on_dismiss: Callable[[DismissReport], None] | None = None,
) -> Snapshot:
    """Make the first roster read start from the known-good coins page (#168).

    The app may have been left on a boost sheet, product page, checkout sheet or
    launcher. A first frame that the surface classifier does not name as the
    settled coins page is reset once before discovery, so whatever happened to
    be on screen is never treated as the roster. A reset that cannot reach the
    page aborts the run with the existing named unexpected-screen failure.
    """
    if is_known_good_coins_page(frame):
        return frame
    trigger = f'start_of_run:{classify_surface(frame).value}'
    reset = _reset_to_known_good(
        context,
        controller,
        trigger=trigger,
        on_dismiss=on_dismiss,
    )
    record = RecoveryRecord(
        scope='start',
        trigger=trigger,
        outcome='recovered' if reset.recovered else 'still_failed',
        detail=reset.detail,
        attempts=reset.attempts,
        surface=reset.surface,
    )
    report.record_recovery(record)
    log.log(
        logging.INFO if reset.recovered else logging.WARNING,
        '%s',
        _event(
            'start_normalisation',
            trigger=trigger,
            outcome=record.outcome,
            reset=reset.as_dict(),
        ),
    )
    if not reset.recovered:
        raise _reset_abort(context, trigger=trigger, reset=reset)
    return reset.snapshot if reset.snapshot is not None else frame


def _finish_on_coins_page(
    context: RunContext,
    controller: Controller,
    report: RunReport,
    artifacts: ArtifactStore,
    log: logging.Logger,
    *,
    on_dismiss: Callable[[DismissReport], None] | None = None,
) -> None:
    try:
        frame = _capture(context.capture)
        if _on_coin_page(frame):
            report.returned_to_coins_page = True
            recorded = _record_frame(report, artifacts, frame, 'balance-after', log)
            report.balance_after = read_coin_balance(recorded)
            _observe_balance(context, report.balance_after, log)
            return
        result = return_to_coins_page(
            controller,
            context.capture,
            context.corpus,
            context.navigate,
            snapshot=frame,
            templates=context.templates,
            route=SurfaceRoute.SHORTCUT,
            settle=context.config.settle_seconds,
            clock=context.clock,
            sleep=context.sleep,
            logger=log,
            on_dismiss=on_dismiss,
        )
        report.returned_to_coins_page = result.returned
        report.return_error = result.error
        if result.returned and result.snapshot is not None:
            recorded = _record_frame(report, artifacts, result.snapshot, 'balance-after', log)
            report.balance_after = read_coin_balance(recorded)
            _observe_balance(context, report.balance_after, log)
    except RunAborted:
        raise
    except RunInterrupted as exc:
        report.returned_to_coins_page = False
        report.return_error = f'stop requested during cleanup: {exc}'
    except Exception as exc:
        report.returned_to_coins_page = False
        report.return_error = f'{type(exc).__name__}: {exc}'
        log.warning('%s', _event('return_failed', detail=report.return_error))


def _record_frame(
    report: RunReport,
    artifacts: ArtifactStore,
    frame: Snapshot,
    name: str,
    log: logging.Logger,
) -> Snapshot:
    """Write a frame and read the report balance back from the recorded copy.

    Reloading the PNG sidecar is deliberate: the summary's balance must be the
    number a human can recover from ``shots/`` with the artifact store, not a
    value that only existed in memory. A failed artifact write is reported but
    does not end the run; the in-memory frame is then the best available copy.
    """
    try:
        paths = artifacts.write(frame, name)
        report.record_shot(name, paths.image)
        return artifacts.load(name)
    except Exception as exc:
        detail = f'{name}: {type(exc).__name__}: {exc}'
        report.record_artifact_error(detail)
        log.warning('%s', _event('artifact_write_failed', detail=detail))
        return frame


def _record_unrecognised_tasks(
    report: RunReport,
    artifacts: ArtifactStore,
    roster: Roster,
    log: logging.Logger,
    *,
    surface: str | None = None,
) -> None:
    """Save one card crop and one ``unrecognised_task`` event per unknown family.

    The crop is cut from the frame that carried the card, not a later frame: the
    sheet rotates, so a fresh capture could be a different row. A failed crop is
    reported through ``artifact_errors`` but does not change the row's deny
    decision or end the walk.
    """
    surface_name = surface or (roster.surface_variant.value if roster.surface_variant is not None else None)
    for entry in roster.unrecognised_entries:
        task = entry.unrecognised_task()
        if task is None or report.unrecognised_recorded(task.identity):
            continue
        crop_name: str | None = None
        frame = entry.frame
        if frame is not None and entry.card_box is not None:
            index = len(report.unrecognised_tasks) + 1
            crop_name = f'unrecognised-{index:02d}-{_crop_slug(entry.title)}'
            try:
                paths = artifacts.write(frame.crop(entry.card_box), crop_name)
                report.record_shot(crop_name, paths.image)
                crop_name = str(paths.image.relative_to(report.run_dir))
            except Exception as exc:
                detail = f'{crop_name}: {type(exc).__name__}: {exc}'
                report.record_artifact_error(detail)
                log.warning('%s', _event('artifact_write_failed', detail=detail))
                crop_name = None
        recorded = replace(task, surface=surface_name, crop=crop_name)
        if not report.record_unrecognised_task(recorded.as_dict(), identity=recorded.identity):
            continue
        event = recorded.as_dict()
        event.pop('event', None)
        log.warning('%s', _event('unrecognised_task', **event))


def _record_unbound_evidence(
    report: RunReport,
    artifacts: ArtifactStore,
    roster: Roster,
    log: logging.Logger,
    *,
    surface: str | None = None,
) -> None:
    """Save the crop for every control or card that could not bind.

    A visible ``GO`` is never silently dropped: it is either on a roster entry
    or recorded here with the frame and card geometry that carried it. The same
    evidence is kept for a recognised title whose card structure was unreadable,
    which is how a bottom-edge row that never joined its action is explained
    instead of disappearing between frames (#226).
    """
    surface_name = surface or (roster.surface_variant.value if roster.surface_variant is not None else None)
    for action in roster.unbound_actions:
        crop_name: str | None = None
        if action.frame is not None and action.card_box is not None:
            index = len(report.unbound_actions) + 1
            stem = _crop_slug(action.title or action.row or action.action.text)
            crop_name = f'unbound-action-{index:02d}-{stem}'
            try:
                paths = artifacts.write(action.frame.crop(action.card_box), crop_name)
                report.record_shot(crop_name, paths.image)
                crop_name = str(paths.image.relative_to(report.run_dir))
            except Exception as exc:
                detail = f'{crop_name}: {type(exc).__name__}: {exc}'
                report.record_artifact_error(detail)
                log.warning('%s', _event('artifact_write_failed', detail=detail))
                crop_name = None
        recorded = replace(action, surface=surface_name, crop=crop_name)
        if not report.record_unbound_action(recorded.as_dict(), identity=action.identity):
            continue
        event = recorded.as_dict()
        event.pop('event', None)
        log.warning('%s', _event('unbound_action', **event))

    for card in roster.unreadable_cards:
        crop_name = None
        if card.frame is not None and card.card_box is not None:
            index = len(report.unreadable_cards) + 1
            crop_name = f'card-unreadable-{index:02d}-{_crop_slug(card.title)}'
            try:
                paths = artifacts.write(card.frame.crop(card.card_box), crop_name)
                report.record_shot(crop_name, paths.image)
                crop_name = str(paths.image.relative_to(report.run_dir))
            except Exception as exc:
                detail = f'{crop_name}: {type(exc).__name__}: {exc}'
                report.record_artifact_error(detail)
                log.warning('%s', _event('artifact_write_failed', detail=detail))
                crop_name = None
        recorded_card = replace(card, surface=surface_name, crop=crop_name)
        if not report.record_unreadable_card(recorded_card.as_dict(), identity=card.identity):
            continue
        event = recorded_card.as_dict()
        event.pop('event', None)
        log.warning('%s', _event('card_unreadable', **event))


def _crop_slug(label: str) -> str:
    """A filename-safe, bounded stem for one unknown card crop."""
    slug = ''.join(character if character.isalnum() else '-' for character in normalize(label))
    slug = '-'.join(part for part in slug.split('-') if part)
    return slug[:48] or 'card'


def _record_failure_frame(
    context: RunContext,
    report: RunReport,
    artifacts: ArtifactStore,
    log: logging.Logger,
    *,
    capture: CaptureSource | None = None,
) -> None:
    """Best-effort final frame for a failed run; never mask the original error."""
    if 'failure' in report.shots:
        return
    try:
        frame = _capture(context.capture if capture is None else capture)
    except RunAborted:
        raise
    except Exception as exc:
        report.record_artifact_error(f'failure frame: {type(exc).__name__}: {exc}')
        log.warning('%s', _event('failure_frame_failed', detail=f'{type(exc).__name__}: {exc}'))
        return
    _record_frame(report, artifacts, frame, 'failure', log)


def _record_abort_frame(
    context: RunContext,
    report: RunReport,
    artifacts: ArtifactStore,
    log: logging.Logger,
    *,
    abort: RunAborted,
) -> None:
    """Keep the screen that triggered a run-level abort (#202).

    The guard's own snapshot is the exact frame that fired; a path built from a
    reset carries the last frame it saw. Only an abort raised without a snapshot
    falls back to a fresh capture, and that capture may not itself abort the
    report a second time.
    """
    if 'failure' in report.shots:
        return
    if abort.snapshot is not None:
        _record_frame(report, artifacts, abort.snapshot, 'failure', log)
        return
    try:
        _record_failure_frame(context, report, artifacts, log)
    except RunAborted as again:
        detail = f'abort frame: {again.reason}'
        report.record_artifact_error(detail)
        log.warning('%s', _event('abort_frame_failed', detail=detail))


def _record_dismissals(report: RunReport, payload: dict[str, Any]) -> None:
    for dismissal in _dismissal_payloads(payload):
        closed = dismissal.get('closed')
        if isinstance(closed, list):
            report.record_popups(str(family) for family in closed)


def _dismissal_payloads(value: Any) -> list[dict[str, Any]]:
    """Find every embedded ``DismissReport.as_dict`` in an executor payload."""
    found: list[dict[str, Any]] = []
    if isinstance(value, dict):
        for key, item in value.items():
            if key in {'dismiss', 'dismissals'}:
                if isinstance(item, dict):
                    found.append(item)
                elif isinstance(item, list):
                    found.extend(entry for entry in item if isinstance(entry, dict))
            else:
                found.extend(_dismissal_payloads(item))
    elif isinstance(value, list):
        for item in value:
            found.extend(_dismissal_payloads(item))
    return found


def _should_notify(report: RunReport, *, notify_on_empty: bool, notify_every_run: bool = False) -> bool:
    if notify_every_run:
        return True
    if not report.ok:
        return True
    return bool(notify_on_empty and not any(task.completed for task in report.tasks))


def _notification(report: RunReport, *, include_balance_delta: bool = False) -> Notification:
    """Build the one message a run sends.

    The body deliberately carries no account data: no nickname, no absolute
    balance and no order/address text. The balance *delta* is included only when
    the operator opts in, because even a small change is account information
    they may not want in a third-party notification service.
    """
    lines = [f'status: {report.status.value}']
    if report.failure is not None:
        lines.append(f'failure: {_failure_line(report.failure)}')
    if report.error:
        lines.append(f'error: {report.error}')
    elif report.detail:
        lines.append(f'detail: {report.detail}')
    lines.append(f'tasks: {_task_count_line(report)}')
    if report.skipped:
        lines.append(f'not run: {_skip_count_line(report)}')
    if include_balance_delta:
        delta = report.balance_delta
        lines.append(f'balance delta: {"unknown" if delta is None else f"{delta:+g}"}')
    lines.append(f'report: {report.summary_path}')
    tags: tuple[str, ...] = ('coins', report.status.value)
    if report.failure_code:
        tags = (*tags, report.failure_code)
    return Notification(
        title=f'aliexpress-coins {report.status.value} {report.run_id}',
        body='\n'.join(lines),
        run_id=report.run_id,
        status=report.status.value,
        tags=tags,
    )


def _task_count_line(report: RunReport) -> str:
    """Counts by dispatched outcome, with the three common outcomes first."""
    counts: dict[str, int] = {}
    for task in report.tasks:
        counts[task.outcome] = counts.get(task.outcome, 0) + 1
    order = ('completed', 'skipped', 'failed')
    parts = [f'{outcome}={counts.pop(outcome, 0)}' for outcome in order]
    parts.extend(f'{outcome}={count}' for outcome, count in sorted(counts.items()))
    return ', '.join(parts)


def _skip_count_line(report: RunReport) -> str:
    """Counts for rows that were never dispatched, grouped by report reason."""
    counts: dict[str, int] = {}
    for skip in report.skipped:
        counts[skip.reason] = counts.get(skip.reason, 0) + 1
    return ', '.join(f'{reason}={count}' for reason, count in sorted(counts.items()))


def _failure_line(failure_dict: dict[str, Any]) -> str:
    code = failure_dict.get('code', 'unknown')
    sentence = failure_dict.get('sentence', '')
    detail = failure_dict.get('detail')
    text = f'{code}: {sentence}' if sentence else str(code)
    return text if not detail else f'{text} ({detail})'


def _delivery_error(exc: Exception) -> str:
    """Name a delivery failure without recording its untrusted message.

    A target URL is a secret when it carries userinfo, and a custom sink can
    raise an exception whose text includes it. The class plus an HTTP status is
    enough to diagnose delivery without ever copying that text into artifacts.
    """
    status = getattr(exc, 'code', None)
    if not isinstance(status, int):
        status = getattr(exc, 'status', None)
    suffix = f' (HTTP {status})' if isinstance(status, int) else ''
    return f'{type(exc).__name__}{suffix}'


def _notify(context: RunContext, report: RunReport, log: logging.Logger) -> None:
    """Deliver one notification after the run's own outcome is already written."""
    notifier = context.notifier
    if notifier is None or not _should_notify(
        report,
        notify_on_empty=context.config.notify_on_empty,
        notify_every_run=context.config.apprise_url is not None,
    ):
        return
    name = getattr(notifier, 'name', type(notifier).__name__)
    record: dict[str, Any] = {'attempted': True, 'ok': False, 'sink': name, 'error': None}
    try:
        notifier.send(_notification(report, include_balance_delta=context.config.notify_balance_delta))
    except Exception as exc:
        record['error'] = _delivery_error(exc)
        log.warning('%s', _event('notification_failed', sink=name, detail=record['error']))
    else:
        record['ok'] = True
        log.info('%s', _event('notification_sent', sink=name, status=report.status.value))
    report.notification = record
    try:
        report.write()
    except Exception as exc:
        log.warning('%s', _event('report_rewrite_failed', detail=f'{type(exc).__name__}: {exc}'))


def _prune(context: RunContext, report: RunReport, log: logging.Logger) -> None:
    """Apply the keep-last-N rule without letting retention fail the run."""
    try:
        pruned = prune_runs(
            report.runs_dir,
            keep=context.config.keep_runs,
            current_run_id=report.run_id,
            logger=log,
        )
    except Exception as exc:
        log.warning('%s', _event('run_prune_failed', detail=f'{type(exc).__name__}: {exc}'))
        return
    if pruned:
        log.info('%s', _event('runs_pruned', keep=context.config.keep_runs, pruned=[path.name for path in pruned]))


def _controller(context: RunContext, frame: Snapshot) -> Controller:
    if context.controller_factory is None:
        raise ConfigError('the run context has neither a controller nor a controller factory')
    return context.controller_factory(frame)


def _spec(entry: RosterEntry) -> AllowedTaskSpec:
    spec = entry.spec
    if spec is None or not entry.allowed:
        raise ValueError(f'{entry.title!r} is not an allowed row')
    return spec


def _identity(entry: RosterEntry) -> str:
    return entry.key if entry.key is not None else entry.title.casefold()


def _capture(source: CaptureSource) -> Snapshot:
    if callable(source):
        return source()
    return source.capture()


def _on_coin_page(snapshot: Snapshot) -> bool:
    return is_coin_page(snapshot)


def _geometry(snapshot: Snapshot) -> dict[str, object]:
    geometry = snapshot.geometry
    return {
        'width': geometry.width,
        'height': geometry.height,
        'density': geometry.density,
        'sdk': geometry.sdk,
        'orientation': geometry.orientation,
        'profile_id': geometry.profile_id,
    }


def _task_duration(context: RunContext, started: float | None) -> float:
    """How long the in-flight task ran before the run stopped, when known."""
    if started is None:
        return 0.0
    return max(0.0, context.clock() - started)


def _event(name: str, **fields: object) -> str:
    return json.dumps({'event': name, **fields}, separators=(',', ':'), sort_keys=True, default=str)


def _guarded_sleep(stop: StopSignal) -> Callable[[float], None]:
    def sleep(seconds: float) -> None:
        if seconds <= 0:
            if stop.is_set():
                raise RunInterrupted('stop requested')
            return
        if stop.wait(seconds):
            raise RunInterrupted('stop requested')

    return sleep


def _guarded_call(function: Callable[..., Any], stop: StopSignal) -> Callable[..., Any]:
    def call(*args: Any, **kwargs: Any) -> Any:
        if stop.is_set():
            raise RunInterrupted('stop requested')
        result = function(*args, **kwargs)
        if stop.is_set():
            raise RunInterrupted('stop requested')
        return result

    return call
