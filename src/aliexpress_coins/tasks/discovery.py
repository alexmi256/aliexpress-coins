"""Open the task list and turn the visible rows into an ordered roster (issue #22).

Discovery has two routes and records which one it took:

* **boost** — ``Earn more`` on the coin page opens the ``Coins boost`` page. The
  page is the fuller list, so it is preferred whenever the label is present.
* **inline** — when ``Earn more`` is absent, the task rows already rendered on
  the coin page are used instead. Missing ``Earn more`` is a normal page
  variant, not a failure.

The roster is a set of *decisions*, not a filtered list. Every task row that has
an action is kept, with the catalogue's allow/deny answer and its reason. A
denied row still records the action it was rendered with for diagnostics, but
:attr:`RosterEntry.dispatch_target` is ``None`` so an executor cannot be handed
a target for it.

The empty ``Coins boost`` page (``There's nothing here yet``) is an arrival, not
a timeout. :func:`discover_roster` applies the #38 route policy: one shortcut
route, at most one warm re-entry when the surface has no usable rows, then
``nothing available``. The variant and every route fired are kept on
:class:`Roster`, ready for the #31 run report.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
import unicodedata
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal, cast

from aliexpress_coins.control.controller import Controller, SwipeRecord, TapRecord
from aliexpress_coins.control.popups import DismissReport, PopupCorpus, _matching_family, dismiss_after
from aliexpress_coins.perception.errors import OcrError, SnapshotError, StateTimeout
from aliexpress_coins.perception.layout import (
    DEFAULT_ACTION_LABELS,
    ProgressBadge,
    Row,
    count_action_boxes,
    find_action_in_row,
    find_progress_badge,
    group_row_clusters,
    group_rows,
    parse_progress_badge,
    row_tolerance,
)
from aliexpress_coins.perception.matching import (
    DEFAULT_MIN_OCR_SCORE,
    DEFAULT_MIN_SCORE,
    find_text,
    normalize,
    similarity,
)
from aliexpress_coins.perception.scroll import (
    SCROLL_START_FRACTION,
    SCROLL_VIEWPORT_FRACTION,
    STABLE_FRAME_MAX_DIFFERENCE,
    frame_difference,
)
from aliexpress_coins.perception.snapshot import Rect, Snapshot, TextBox
from aliexpress_coins.perception.state import (
    MINI_APP_TITLES,
    TASK_TITLES,
    CaptureSource,
    Classification,
    Observation,
    ScreenState,
    classify,
)
from aliexpress_coins.perception.templates import TemplateStore
from aliexpress_coins.perception.waits import STABLE_MAX_DIFFERENCE, frame_signature, signature_difference
from aliexpress_coins.tasks.catalogue import (
    DEFAULT_DENY_REASON,
    TIMED_VISIT_KEY,
    TIMED_VISIT_MARGIN_SECONDS,
    AllowedTaskSpec,
    DecisionKind,
    DispatchAuthorization,
    TaskCatalogue,
    TaskCategory,
    TaskDecision,
    TaskPolicyContext,
    infer_timed_visit,
)
from aliexpress_coins.tasks.errors import RosterLogError
from aliexpress_coins.tasks.families import FamilyEvidence
from aliexpress_coins.tasks.surface import (
    BOOST_MARKER,
    BOOST_MARKERS,
    EMPTY_BOOST_MARKER,
    STREAK_CARD_HEIGHT_RATIO,
    STREAK_CONTROL_LABELS,
    STREAK_MARKER,
    SURFACE_REFRESH_LIMIT,
    RouteFirer,
    Surface,
    SurfaceRoute,
    classify_surface,
    has_task_rows,
    is_boost_page,
    is_empty_boost,
    is_inline_summary,
)

__all__ = [
    'BOOST_MARKER',
    'BOOST_MARKERS',
    'DEFAULT_BOOST_INTERVAL',
    'DEFAULT_BOOST_TIMEOUT',
    'DEFAULT_OBSERVATION_CAP',
    'EARN_MORE_LABEL',
    'EMPTY_BOOST_MARKER',
    'INFERRED_TIMED_KEY',
    'INFERRED_TIMED_MARGIN_SECONDS',
    'MAX_ROSTER_SCROLLS',
    'ROSTER_LOG_NAME',
    'ROSTER_OBSERVATION_SCHEMA',
    'BoostList',
    'BoostOpenResult',
    'CoinPageWait',
    'DiscoveryResult',
    'DiscoveryRoute',
    'Roster',
    'RosterChange',
    'RosterDiff',
    'RosterEntry',
    'RosterLog',
    'RosterObservation',
    'RosterObserver',
    'RosterRow',
    'RosterSplitFailure',
    'RosterStatus',
    'UnboundAction',
    'UnreadableCard',
    'UnrecognisedTask',
    'collect_roster',
    'diff_rosters',
    'discover_roster',
    'enumerate_roster',
    'infer_timed_decision',
    'infer_timed_task',
    'is_boost_page',
    'is_empty_boost',
    'is_inline_summary',
    'merge_orphan_known_titles',
    'merge_rosters',
    'observe_roster',
    'open_boost_list',
    'orphan_subtitle_patterns',
    'read_roster_log',
    'row_has_claimed_marker',
    'wait_for_coin_page',
]

EARN_MORE_LABEL = 'Earn more'
"""The control that opens the full task list from the coin page.

The 2026-11-29 inline summary renders it as ``Earn more >``; the fuzzy lookup
matches the label without treating the chevron as part of the name (#183).
"""

DEFAULT_BOOST_TIMEOUT = 30.0
"""How long to wait for the boost destination after tapping ``Earn more``."""

DEFAULT_BOOST_INTERVAL = 1.0
"""How often to capture while waiting for the boost destination."""

BOOST_HEADER_NAMES = ' or '.join(repr(marker) for marker in BOOST_MARKERS)
"""The measured sheet headers, named in one failure sentence."""

BOOST_RETAP_STABLE_POLLS = 2
"""Consecutive post-tap frames that must match the pre-tap frame before re-tapping.

Two polls at :data:`DEFAULT_BOOST_INTERVAL` are long enough for the measured
sheet animation (~2 s) to start, so a page that is merely slow to render is not
tapped twice. The same rule caps ``Earn more`` at two attempts.
"""

ROSTER_OBSERVATION_SCHEMA = 1
"""The schema written on every ``roster.jsonl`` line."""

ROSTER_LOG_NAME = 'roster.jsonl'
"""The append-only observation log inside one run directory."""

DEFAULT_OBSERVATION_CAP = 13
"""The standalone default number of re-enumerations a run may make.

The engine derives its own observation cap from the task budget (#166), which
is now the catalogue's ``max_per_run * max_task_attempts`` need bounded by the
64-dispatch absolute ceiling. This constant is only the fallback for a caller
that supplies no cap; it is a churn guard, not a work budget.
"""

MAX_ROSTER_SCROLLS = 8
"""How many downward swipes may be spent reading the whole boost list.

The list scrolls but has no page count. Eight viewport-sized swipes reach the
end of the measured list with room to spare; the search also stops on a stable
frame or on a frame that names no new row. The bound is explicit so a server
that keeps appending rows cannot hold discovery forever.
"""

ROSTER_RESTORE_START_FRACTION = 0.40
ROSTER_RESTORE_END_FRACTION = 0.95
"""Where an upward restore gesture begins and ends.

The sheet's red header occupies the top of the frame, so a restore that starts
at the downward swipe's end point (``0.20`` of the height) begins on the header
and never moves the list. Issue #137 left the sheet at the bottom for exactly
that reason. The restore starts inside the list instead and drags down towards
the bottom inset; both points are frame fractions, not pixels.

The span is deliberately the same ``0.55`` of the height as a downward read.
A shorter restore could leave a long list mid-way after ``revealing_scrolls +
1`` swipes and then be read as if it were the top.
"""

_MAX_TASKS_ENV = 'AECOINS_MAX_TASKS_PER_RUN'
_MAX_OBSERVATIONS_ENV = 'AECOINS_MAX_ROSTER_OBSERVATIONS'

INFERRED_TIMED_KEY = TIMED_VISIT_KEY
"""The synthetic catalogue key for a duration row that no allow rule names.

The key is deliberately one family, not a per-label hash: the second sighting
is the same inferred visit until a measured `specs/tasks.yaml` entry replaces
it. It never receives an allow pattern in the catalogue, so a duration on a
spending, cart, redeem or share card cannot be laundered into this family.
"""

INFERRED_TIMED_MARGIN_SECONDS = TIMED_VISIT_MARGIN_SECONDS
"""The conservative margin added to a stated dwell before the poll bound.

The browse executor polls the right-edge chip and stops when its digits vanish;
this margin bounds that poll rather than becoming a fixed sleep. It is large
enough for the measured clear (about 15.6 s for a 15 s row) without turning an
unrecognised card into a long blind wait.
"""

_REWARD = re.compile(r'^\s*[+\uff0b]\s*\d')
_REWARD_WORDS = frozenset({'coin', 'coins'})
_CHECKMARK_WORDS = frozenset({'check', 'checked'})
"""The normalised text of a drawn claimed-row check, including ``✓``/``✔``."""

_CLAIMED_MARKER_WORDS = _CHECKMARK_WORDS | frozenset({'claimed', 'collected', 'completed', 'done', 'finished'})
"""Text that is positive evidence a row is already claimed.

A missing action is not evidence: a card caught mid-render has its title and
subtitle painted but not yet its control (#195). Only a drawn completion marker,
a completed progress badge, or two settled samples that both show no action may
settle a family.
"""

_KNOWN_ROW_TITLES: tuple[str, ...] = (*TASK_TITLES, *MINI_APP_TITLES, STREAK_MARKER)
"""Text that names a task surface or a shortcut tile, never another row's copy.

The card heading is included because the streak card is a task surface. The
mini-app strip is included because its tiles sit directly below the task rows
and must not be read as the row above them. A recognised task title is never
another row's subtitle: if one appears there, the split failed, whatever the
similarity score says.
"""


class DiscoveryRoute(StrEnum):
    """Which surface the roster came from."""

    BOOST = 'boost'
    INLINE = 'inline'


class RosterStatus(StrEnum):
    """Whether the roster contains anything worth dispatching."""

    AVAILABLE = 'available'
    NOTHING_AVAILABLE = 'nothing available'


@dataclass(frozen=True, slots=True)
class UnrecognisedTask:
    """One card the catalogue did not name, with the evidence to file it.

    The record is deliberately self-contained: fragments, subtitle, action
    glyph, badge and card geometry are enough for the daily supervisor to
    reconstruct the family without replaying the phone. ``crop`` is added by
    the run that saves the card image; discovery itself never writes files.
    """

    title: str
    label_fragments: tuple[str, ...] = ()
    subtitle: str | None = None
    action: str | None = None
    badge: str | None = None
    card_geometry: Rect | None = None
    surface: str | None = None
    crop: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, 'label_fragments', tuple(self.label_fragments))

    @property
    def label(self) -> str:
        """Alias for the reconstructed (or still fragmented) label."""
        return self.title

    @property
    def identity(self) -> str:
        """Stable dedupe key for one run: normalised label plus fragments."""
        fragments = ' | '.join(normalize(fragment) for fragment in self.label_fragments if normalize(fragment))
        return f'{normalize(self.title)}::{fragments}'

    def as_dict(self) -> dict[str, object]:
        """Render the structured ``unrecognised_task`` event."""
        geometry = None if self.card_geometry is None else list(self.card_geometry)
        return {
            'event': 'unrecognised_task',
            'label': self.title,
            'label_fragments': list(self.label_fragments),
            'subtitle': self.subtitle,
            'action': self.action,
            'action_glyph': self.action,
            'badge': self.badge,
            'card_geometry': geometry,
            'card_box': geometry,
            'surface': self.surface,
            'crop': self.crop,
        }


@dataclass(frozen=True, slots=True)
class UnboundAction:
    """One visible task control that no roster row could own.

    The action is evidence, not a tap target. Discovery records it so a visible
    ``GO`` cannot disappear between frames: the card crop and the frame it came
    from let an operator see which row failed to bind. ``title`` is the row's
    best title read (``None`` when the action row had no legible title) and
    ``row`` is the full OCR text of that row.
    """

    action: TextBox
    row: str
    title: str | None = None
    key: str | None = None
    card_box: Rect | None = None
    surface: str | None = None
    crop: str | None = None
    frame: Snapshot | None = field(default=None, compare=False, repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, 'row', self.row.strip())

    @property
    def identity(self) -> str:
        """Stable dedupe key across frames: card title/row plus control label."""
        title = normalize(self.title) if self.title is not None else ''
        return f'{title}::{normalize(self.row)}::{normalize(self.action.text)}::{self.key or ""}'

    @property
    def card_geometry(self) -> Rect | None:
        """Alias for :attr:`card_box`, in ``(left, top, right, bottom)`` form."""
        return self.card_box

    def as_dict(self) -> dict[str, object]:
        """Render the structured ``action_unbound`` event."""
        geometry = None if self.card_box is None else list(self.card_box)
        return {
            'event': 'unbound_action',
            'code': 'action_unbound',
            'title': self.title,
            'label': self.title,
            'key': self.key,
            'row': self.row,
            'action': self.action.text,
            'action_glyph': self.action.text,
            'action_box': list(self.action.bbox),
            'action_target': list(self.action.center),
            'card_geometry': geometry,
            'card_box': geometry,
            'surface': self.surface,
            'crop': self.crop,
        }


@dataclass(frozen=True, slots=True)
class UnreadableCard:
    """A catalogued title whose card copy could not be read around it.

    The geometry is kept separately from :attr:`RosterEntry.card_box` because
    there is no entry to attach it to: the title was recognised but no readable
    card structure (subtitle, reward, badge or control) proved it.
    """

    title: str
    key: str | None = None
    allowed: bool = True
    card_box: Rect | None = None
    surface: str | None = None
    crop: str | None = None
    frame: Snapshot | None = field(default=None, compare=False, repr=False)

    @property
    def identity(self) -> str:
        geometry = '' if self.card_box is None else ','.join(str(value) for value in self.card_box)
        return f'{normalize(self.title)}::{self.key or ""}::{geometry}'

    def as_dict(self) -> dict[str, object]:
        """Render the structured ``card_unreadable`` event."""
        geometry = None if self.card_box is None else list(self.card_box)
        return {
            'event': 'card_unreadable',
            'code': 'action_unbound',
            'title': self.title,
            'key': self.key,
            'card_geometry': geometry,
            'card_box': geometry,
            'surface': self.surface,
            'crop': self.crop,
        }


@dataclass(frozen=True, slots=True)
class RosterEntry:
    """One task row and the policy decision attached to it.

    ``action`` is the row's own control box. ``dispatch_target`` is deliberately
    the only target an executor should read: it is ``None`` for a denied entry,
    so a refused row cannot be tapped by accident. ``policy_context`` preserves
    which OCR elements belong to the row and which belong to its neighbours, so
    the dispatch gate can repeat the decision without trusting flattened copy.

    ``claimed`` is positive evidence: a drawn completion marker or a completed
    progress badge. A title/subtitle card whose control is merely absent is a
    *candidate* (``claim_samples``), not a claim; a card is only promoted to
    claimed when two settled samples show the same family with no action. That
    keeps a mid-render row from settling a family it has not earned (#195).
    """

    title: str
    subtitle: str | None
    action: TextBox | None
    progress: ProgressBadge | None
    decision: TaskDecision
    row: Row
    authorization: DispatchAuthorization | None = None
    policy_context: TaskPolicyContext | None = None
    card_box: Rect | None = None
    """The card's own geometry, used to save a crop instead of the full frame."""
    label_fragments: tuple[str, ...] = ()
    """The title/subtitle fragments the card parser assembled into this label."""
    reconstructed: bool = False
    """Whether geometry joined a fragmented OCR label into the reported title."""
    inferred: bool = False
    """Whether the timed-visit heuristic created this entry's allow decision."""
    frame: Snapshot | None = field(default=None, compare=False, repr=False)
    """The captured frame the card was read from; never part of the report."""
    claimed: bool = False
    claim_samples: int = field(default=0, compare=False, repr=False)
    """How many settled samples read this family as a no-action card.

    ``1`` is an unconfirmed candidate. A second sample confirms it, unless any
    sample in the union carries a live dispatch target, which always wins.
    """

    def __post_init__(self) -> None:
        object.__setattr__(self, 'label_fragments', tuple(self.label_fragments))

    @property
    def allowed(self) -> bool:
        """Whether the catalogue allows this row."""
        return self.decision.allowed

    @property
    def card_geometry(self) -> Rect | None:
        """Alias for :attr:`card_box`, in ``(left, top, right, bottom)`` form."""
        return self.card_box

    @property
    def snapshot(self) -> Snapshot | None:
        """Alias for the frame this row was read from."""
        return self.frame

    @property
    def surface_label(self) -> str:
        """The label the surface actually printed for this row.

        This is the only label an executor may search for. The catalogue's
        patterns describe the same family but are not guaranteed to be the
        rendered copy (the 2026-11-29 sheet changed row wording), and a
        hard-coded title is exactly how an executor ends up looking for a
        title the surface does not use (issue #183).
        """
        return self.title

    @property
    def match_labels(self) -> tuple[str, ...]:
        """Labels an executor may use when relocating this row on a frame.

        The surface's own label comes first. The catalogue's patterns follow as
        aliases, so an executor still finds its family when a layout changes the
        row copy without changing what the task is. Duplicates are collapsed by
        the matching layer's normalisation.
        """
        labels: list[str] = [self.title]
        if self.spec is not None:
            labels.extend(self.spec.label_patterns)
        seen: set[str] = set()
        unique: list[str] = []
        for label in labels:
            identity = normalize(label)
            if not identity or identity in seen:
                continue
            seen.add(identity)
            unique.append(label)
        return tuple(unique)

    @property
    def card_patterns(self) -> tuple[str, ...]:
        """Labels that prove this row's family, including measured card subtitles.

        These are the catalogue's title patterns plus the subtitle copy the
        measured card renders around its control. They locate a split card and
        prove the title and button belong together; they are not additional
        allow patterns.
        """
        if self.spec is None:
            return ()
        return (*self.spec.label_patterns, *self.spec.card_subtitles)

    @property
    def denied(self) -> bool:
        """Whether the catalogue refused this row."""
        return self.decision.denied

    @property
    def unrecognised(self) -> bool:
        """Whether this row failed the default deny and was not inferred.

        An explicit deny rule is *not* an unknown family: it was recognised and
        refused. The heuristic also removes a duration row from this set because
        it becomes a guessed-but-allowed timed visit.
        """
        return self.key is None and self.rule is None and not self.inferred

    def unrecognised_task(self) -> UnrecognisedTask | None:
        """The unknown-family event for this row, or ``None`` when it is known."""
        if not self.unrecognised:
            return None
        return UnrecognisedTask(
            title=self.title,
            label_fragments=self.label_fragments or (self.title,),
            subtitle=self.subtitle,
            action=self.action.text if self.action is not None else None,
            badge=self.progress_text,
            card_geometry=self.card_box,
        )

    @property
    def unrecognised_event(self) -> dict[str, object] | None:
        """Render the unknown-family event without a surface or saved crop."""
        task = self.unrecognised_task()
        return None if task is None else task.as_dict()

    @property
    def kind(self) -> DecisionKind:
        """The allow/deny decision for this row."""
        return self.decision.decision

    @property
    def key(self) -> str | None:
        """The allowed catalogue key, or ``None`` when refused."""
        return self.decision.spec.key if self.decision.spec is not None else None

    @property
    def category(self) -> TaskCategory | None:
        """The allowed task category, or ``None`` when refused."""
        return self.decision.spec.category if self.decision.spec is not None else None

    @property
    def spec(self) -> AllowedTaskSpec | None:
        """The allowed task spec, or ``None`` when refused."""
        return self.decision.spec

    @property
    def rule(self) -> str | None:
        """The catalogue rule that matched, including the default-deny miss."""
        return self.decision.rule

    @property
    def reason(self) -> str | None:
        """The refusal reason, or ``None`` when the row is allowed."""
        return self.decision.reason

    @property
    def deny_reason(self) -> str | None:
        """Alias for :attr:`reason`, in the catalogue's vocabulary."""
        return self.decision.deny_reason

    @property
    def action_target(self) -> TextBox | None:
        """The rendered action box, kept even for a refused row."""
        return self.action

    @property
    def dispatch_target(self) -> TextBox | None:
        """The action an executor may tap: never a refused row's control."""
        return self.action if self.allowed else None

    @property
    def authorized(self) -> bool:
        """Whether the dispatch gate minted a token for exactly this row.

        A roster row is a *candidate*. Only a row that carries a sealed
        :class:`~aliexpress_coins.tasks.catalogue.DispatchAuthorization` may be
        handed to an executor; that is how a bypass fails before a tap.
        """
        token = self.authorization
        return token is not None and token.covers(key=self.key, title=self.title, category=self.category)

    @property
    def dispatchable(self) -> bool:
        """Whether this row is both allowed and has an action to tap."""
        return self.allowed and self.action is not None

    @property
    def progress_text(self) -> str | None:
        """The progress badge exactly as OCR read it, if present."""
        return self.progress.text if self.progress is not None else None

    def as_dict(self) -> dict[str, object]:
        """Render the row for ``run.json`` without losing its decision."""
        record = self.decision.as_dict()
        record.update(
            {
                'row': self.row.text,
                'progress': (
                    {
                        'text': self.progress.text,
                        'completed': self.progress.completed,
                        'total': self.progress.total,
                    }
                    if self.progress is not None
                    else None
                ),
                'action': (
                    {
                        'text': self.action.text,
                        'box': list(self.action.bbox),
                        'target': list(self.action.center),
                    }
                    if self.action is not None
                    else None
                ),
                'dispatchable': self.dispatchable,
                'claimed': self.claimed,
                'claim_samples': self.claim_samples,
                'inferred': self.inferred,
                'reconstructed': self.reconstructed,
                'label_fragments': list(self.label_fragments),
                'card_geometry': list(self.card_box) if self.card_box is not None else None,
                'authorized': self.authorized,
                'authorization': (
                    {
                        'key': self.authorization.key,
                        'category': self.authorization.category.value,
                        'catalogue_version': self.authorization.catalogue_version,
                        'rule': self.authorization.rule,
                        'surface': self.authorization.surface,
                        'sequence': self.authorization.sequence,
                    }
                    if self.authorization is not None
                    else None
                ),
                'dispatch_target': list(self.dispatch_target.center) if self.dispatch_target is not None else None,
            },
        )
        return record


@dataclass(frozen=True, slots=True)
class RosterSplitFailure:
    """A known task title consumed by another row's copy.

    ``recovered`` means the title had its own OCR box and the row was split back
    apart. An unrecovered failure leaves the action unassigned: dispatching the
    container row with another task's button is never a safe fallback.

    ``attributed_to`` names the row that actually carried the shared action when
    that row's title differs from ``container_title``. It is evidence, not an
    ownership claim: the action is withheld from dispatch and still counts as
    unassigned (#185).

    ``attributed_key`` is the catalogue key of that row. It is the stable
    identity across samples: a later read may use another allowed label for the
    same family, and the action must stay withheld there too. It is internal
    evidence, not part of the run schema.

    ``settled`` means every owner the split could belong to can never dispatch
    again today: it was refused, denied, blacklisted, excluded or is already
    claimed. The withhold is then evidence rather than unfinished work and must
    not keep the night open (#191, #197). The flag is recomputed by
    :class:`Roster` against its entries and day-state identities.

    ``owner_dispositions`` is the catalogue answer for the split and container
    titles captured when the frame was read: ``(title, key, allowed)``. A
    ``None`` key is the default deny (``unrecognised``), which is *not* a
    refusal: an unknown owner could still be a row the app offers. It is
    internal evidence, not part of the run schema.
    """

    title: str
    container_title: str | None
    row: str
    recovered: bool
    detail: str
    attributed_to: str | None = None
    attributed_key: str | None = field(default=None, compare=False, repr=False)
    settled: bool = False
    owner_dispositions: tuple[tuple[str, str | None, bool], ...] = field(default=(), compare=False, repr=False)

    @property
    def attribution(self) -> Literal['settled', 'blocking'] | None:
        """Whether this attributed withhold is settled or still blocking."""
        if self.recovered or self.attributed_to is None:
            return None
        return 'settled' if self.settled else 'blocking'

    @property
    def settlement(
        self,
    ) -> (
        Literal[
            'settled_by_attribution',
            'settled_by_container',
            'settled_by_title',
            'blocking',
        ]
        | None
    ):
        """How an unrecovered withhold reads in the report.

        The settled directions are kept distinct (#191, #197): a split settled
        through its attributed row/key is not the same evidence as one settled
        because its container or its own title is refused.
        """
        if self.recovered:
            return None
        if not self.settled:
            return 'blocking'
        if self.attributed_to is not None or self.attributed_key is not None:
            return 'settled_by_attribution'
        if self.container_title is not None:
            return 'settled_by_container'
        return 'settled_by_title'

    @property
    def blocking(self) -> bool:
        """Whether this unrecovered split still leaves unfinished work."""
        return not self.recovered and not self.settled

    def as_dict(self) -> dict[str, object]:
        """Render the failure for ``run.json`` and the roster log."""
        return {
            'title': self.title,
            'container_title': self.container_title,
            'row': self.row,
            'recovered': self.recovered,
            'detail': self.detail,
            'attributed_to': self.attributed_to,
            'settled': self.settled,
            'attribution': self.attribution,
            'settlement': self.settlement,
        }


def _attribute_split_actions(
    entries: Sequence[RosterEntry],
    failures: Sequence[RosterSplitFailure],
) -> tuple[RosterSplitFailure, ...]:
    """Name the row that absorbed an unrecovered split's action, if any.

    ``enumerate_roster`` records the attribution for the frame it read. A merge
    can add the action back from another sample under the container title, so
    the final roster repeats the check against its own rows. This is evidence
    only: :func:`_withhold_split_actions` takes the control away from that row.
    """
    by_title = {normalize(entry.title): entry for entry in entries}
    enriched: list[RosterSplitFailure] = []
    for failure in failures:
        if failure.recovered or failure.attributed_to is not None or failure.container_title is None:
            enriched.append(failure)
            continue
        container = by_title.get(normalize(failure.container_title))
        if container is not None and container.action is not None:
            enriched.append(replace(failure, attributed_to=container.title, attributed_key=container.key))
        else:
            enriched.append(failure)
    return tuple(enriched)


def _settle_split_attributions(
    entries: Sequence[RosterEntry],
    failures: Sequence[RosterSplitFailure],
    settled_families: Collection[str],
) -> tuple[RosterSplitFailure, ...]:
    """Mark whether each split sits only on rows that cannot dispatch.

    A refused or denied row, a row already claimed on the sheet, and a family
    the day state has settled (blacklisted, daily limit reached, or no executor)
    can never be dispatched today. Withholding its shared action is still
    correct, but it is evidence rather than unfinished work (#191).

    Every owner an unrecovered split could belong to is a candidate: its split
    title, its container title, and the attributed row when there is one. An
    attributed row that cannot dispatch settles the split exactly as #191
    established. When attribution cannot settle it, the split settles only if
    *every* candidate is refused or settled (#197). A candidate the catalogue
    allows, or one it does not recognise, could still be the row the shared
    control belongs to, so it keeps blocking.
    """
    by_title = {normalize(entry.title): entry for entry in entries}
    by_key = {entry.key: entry for entry in entries if entry.key is not None}
    settled = set(settled_families)
    result: list[RosterSplitFailure] = []
    for failure in failures:
        if failure.recovered:
            result.append(failure if not failure.settled else replace(failure, settled=False))
            continue
        owner = by_key.get(failure.attributed_key) if failure.attributed_key is not None else None
        if owner is None and failure.attributed_to is not None:
            owner = by_title.get(normalize(failure.attributed_to))
        if owner is not None:
            owner_settled = (
                owner.claimed
                or (owner.key is not None and owner.key in settled)
                or (owner.rule is not None and owner.rule in settled)
                or (owner.denied and owner.rule is not None)
            )
        else:
            owner_settled = failure.attributed_key is not None and failure.attributed_key in settled
        if not owner_settled:
            owner_settled = _all_split_owners_refused(failure, by_title, by_key, settled)
        result.append(failure if failure.settled == owner_settled else replace(failure, settled=owner_settled))
    return tuple(result)


def _all_split_owners_refused(
    failure: RosterSplitFailure,
    by_title: Mapping[str, RosterEntry],
    by_key: Mapping[str, RosterEntry],
    settled: Collection[str],
) -> bool:
    """Whether every owner this unrecovered split could belong to is refused.

    The split title, the container title and (when present) the attributed row
    are all candidates. An unrecognised candidate is deliberately *not*
    refused: the policy refused it by default, but the app may still offer the
    family under a label the catalogue has not learned yet. Treating that as
    settled would exempt a shared control on live work.
    """
    dispositions = {normalize(title): (key, allowed) for title, key, allowed in failure.owner_dispositions}
    candidates: list[tuple[str, str | None]] = [(failure.title, None)]
    if failure.container_title is not None:
        candidates.append((failure.container_title, None))
    if failure.attributed_to is not None:
        candidates.append((failure.attributed_to, failure.attributed_key))
    return all(_split_owner_refused(title, key, by_title, by_key, dispositions, settled) for title, key in candidates)


def _split_owner_refused(
    title: str,
    key_hint: str | None,
    by_title: Mapping[str, RosterEntry],
    by_key: Mapping[str, RosterEntry],
    dispositions: Mapping[str, tuple[str | None, bool]],
    settled: Collection[str],
) -> bool:
    """Whether one candidate owner can never dispatch again today."""
    disposition = dispositions.get(normalize(title))
    candidate_key = key_hint
    if candidate_key is None and disposition is not None:
        candidate_key = disposition[0]
    owner = by_title.get(normalize(title))
    if owner is None and candidate_key is not None:
        owner = by_key.get(candidate_key)
    if owner is not None:
        return bool(
            owner.claimed
            or (owner.key is not None and owner.key in settled)
            or (owner.rule is not None and owner.rule in settled)
            or (owner.denied and owner.rule is not None)
        )
    if candidate_key is not None and candidate_key in settled:
        return True
    if disposition is None:
        return False
    _, allowed = disposition
    if allowed:
        return False
    # A deny rule refuses the family; a default deny (no key) is unknown.
    return candidate_key is not None


def _record_split_owner_dispositions(
    catalogue: TaskCatalogue,
    failures: Sequence[RosterSplitFailure],
) -> tuple[RosterSplitFailure, ...]:
    """Attach each split's catalogue answer for its candidate titles (#197).

    ``Roster`` settles a split against its merged entries and day state, but it
    does not carry the catalogue. Recording the candidate answers at read time
    keeps that settlement available after a merge and lets an unknown title stay
    distinguishable from a refused one.
    """
    enriched: list[RosterSplitFailure] = []
    for failure in failures:
        if failure.recovered:
            enriched.append(failure)
            continue
        titles = [failure.title]
        for title in (failure.container_title, failure.attributed_to):
            if title is not None and all(normalize(title) != normalize(seen) for seen in titles):
                titles.append(title)
        dispositions: list[tuple[str, str | None, bool]] = []
        for title in titles:
            decision = catalogue.decide(title)
            dispositions.append((title, decision.rule, decision.allowed))
        enriched.append(replace(failure, owner_dispositions=tuple(dispositions)))
    return tuple(enriched)


def _withhold_split_actions(
    entries: Sequence[RosterEntry],
    failures: Sequence[RosterSplitFailure],
) -> tuple[RosterEntry, ...]:
    """Remove an action from a row that cannot prove it owns it.

    An unrecovered split leaves its title and the row it was rendered in
    ambiguous. A later merge can restore an action to that container row, which
    would make the very control the failure warned about dispatchable. The
    action is withheld from both names and from the catalogue family they name,
    until a read assigns it to the orphan title itself (#185).
    """
    ambiguous = {
        normalize(title)
        for failure in failures
        if not failure.recovered
        for title in (failure.attributed_to, failure.container_title)
        if title is not None
    }
    ambiguous_keys = {
        failure.attributed_key for failure in failures if not failure.recovered and failure.attributed_key is not None
    }
    if not ambiguous and not ambiguous_keys:
        return tuple(entries)
    return tuple(
        replace(entry, action=None)
        if entry.action is not None
        and (normalize(entry.title) in ambiguous or (entry.key is not None and entry.key in ambiguous_keys))
        else entry
        for entry in entries
    )


def _aligned_card_keys(
    titles: Sequence[str],
    keys: Sequence[str | None],
) -> tuple[str | None, ...]:
    """Align failure keys with their titles, padding legacy rosters with ``None``."""
    aligned = tuple(keys[: len(titles)])
    return aligned + (None,) * (len(titles) - len(aligned))


def _reconcile_card_structure(
    entries: Sequence[RosterEntry],
    titles: Sequence[str],
    keys: Sequence[str | None],
    failures: int,
    settled_families: Sequence[str] = (),
) -> tuple[int, tuple[str, ...], tuple[str | None, ...]]:
    """Drop card-structure failures for families already settled for the day.

    A family is settled when the roster read it as a row (issue #155) or when the
    day state already accounts for it (issue #171): claimed to its daily limit,
    blacklisted, refused by policy, or excluded because no executor owns its
    category. A settled family's unreadable card is not unfinished work, so it
    must not keep the night open. A title nothing settles stays a failure.

    Identity follows the row merge: the catalogue key when the failure and a row
    name the same key, otherwise the normalised title. The key covers both
    allowed families and explicit deny rules, including a differently worded
    label for the same family.
    """
    keys = _aligned_card_keys(titles, keys)
    if not titles:
        return failures, (), ()
    row_titles = {normalize(entry.title) for entry in entries}
    row_keys = {entry.rule for entry in entries if entry.rule is not None}
    row_keys.update(settled_families)
    kept_titles: list[str] = []
    kept_keys: list[str | None] = []
    seen: set[tuple[str, str]] = set()
    for title, key in zip(titles, keys, strict=True):
        if key is not None and key in row_keys:
            continue
        if normalize(title) in row_titles:
            continue
        identity = ('key', key) if key is not None else ('title', normalize(title))
        if identity in seen:
            continue
        seen.add(identity)
        kept_titles.append(title)
        kept_keys.append(key)
    if tuple(kept_titles) == tuple(titles):
        return failures, tuple(kept_titles), tuple(kept_keys)
    # Preserve any count that has no title to reconcile against (a legacy or
    # hand-built roster), rather than silently clearing the failure.
    untitled = max(0, failures - len(titles))
    return len(kept_titles) + untitled, tuple(kept_titles), tuple(kept_keys)


def infer_timed_decision(
    title: str,
    subtitle: str | None = None,
    *,
    card_text: str | None = None,
    action: str | None = None,
) -> TaskDecision | None:
    """Turn a plain-text duration on an unknown card into a timed visit.

    This is deliberately a *post-policy* heuristic. The caller must already
    have received the catalogue's default deny (``rule is None``); an explicit
    deny rule never reaches here. The card text is checked once more for
    purchase/cart/order/redeem/share language so a duration cannot outrank the
    deny list even when a future catalogue rule is missing.

    The returned decision is a synthetic ``browse_wait`` family with the
    measured-dwell margin. It is not a catalogue allow pattern and does not
    change the YAML: the second sighting remains visible until a measured
    contract is added to ``specs/tasks.yaml``.
    """
    if not title.strip():
        return None
    text = ' '.join(part.strip() for part in (title, subtitle, card_text) if part and part.strip())
    timed = infer_timed_visit(title.strip(), text)
    if timed is None:
        return None
    spec, matched, field = timed
    return TaskDecision(
        title=title,
        subtitle=subtitle,
        decision=DecisionKind.ALLOW,
        rule=spec.key,
        reason=None,
        spec=spec,
        matched_pattern=matched,
        matched_field=field,
        inferred=True,
    )


def infer_timed_task(entry: RosterEntry) -> TaskDecision | None:
    """Apply :func:`infer_timed_decision` to an otherwise unrecognised entry."""
    if not entry.unrecognised and not (entry.inferred and entry.decision.allowed):
        return None
    title = entry.title
    subtitle = entry.subtitle
    context = entry.policy_context
    if context is not None:
        owned_title = ' '.join(context.title_elements)
        if not owned_title or normalize(owned_title) != normalize(title):
            return None
        if subtitle is not None and normalize(' '.join(context.subtitle_elements)) != normalize(subtitle):
            subtitle = None
    card_text = ' '.join(
        (
            title,
            subtitle or '',
            ' '.join(entry.label_fragments),
            entry.row.text,
        ),
    )
    return infer_timed_decision(
        title,
        subtitle,
        card_text=card_text,
        action=entry.action.text if entry.action is not None else None,
    )


def _merge_unbound_actions(actions: Iterable[UnboundAction]) -> tuple[UnboundAction, ...]:
    """Union unbound controls by card identity, keeping the richest evidence."""
    merged: dict[str, UnboundAction] = {}
    for action in actions:
        identity = action.identity
        existing = merged.get(identity)
        if existing is None:
            merged[identity] = action
            continue
        if (existing.frame is None and action.frame is not None) or (
            existing.card_box is None and action.card_box is not None
        ):
            merged[identity] = action
    return tuple(merged.values())


def _reconcile_unbound_actions(
    entries: Sequence[RosterEntry],
    actions: Sequence[UnboundAction],
) -> tuple[UnboundAction, ...]:
    """Drop a control another sampled frame bound to the same card.

    A frame can show the title before its control; the next frame (or the same
    scroll position after settling) binds the two. The descriptor from the
    earlier frame is then evidence that was resolved, not an unbound action.
    A split failure deliberately withholds an action, so its entry has no
    action and the descriptor survives until the conflict is settled.
    """
    live_actions = {entry.action for entry in entries if entry.action is not None}
    live_titles = {normalize(entry.title) for entry in entries if entry.action is not None}
    kept: list[UnboundAction] = []
    for action in _merge_unbound_actions(actions):
        if action.action in live_actions:
            continue
        if action.title is not None and normalize(action.title) in live_titles:
            continue
        kept.append(action)
    return tuple(kept)


def _unbound_actions_in_frame(
    snapshot: Snapshot,
    rows: Sequence[Row],
    action_labels: Sequence[str],
    assigned_actions: Collection[TextBox],
    catalogue: TaskCatalogue,
    *,
    excluded_ids: Collection[int] = (),
) -> tuple[UnboundAction, ...]:
    """Name every visible action in one frame that no row has owned yet.

    The count check already notices a mismatch; this keeps the control itself
    (with the row and card geometry around it) so the run can save a crop and
    report the parse failure instead of dropping the evidence. A split-failure
    orphan is excluded: that control already has a named conflict and must stay
    withheld without being counted twice.
    """
    unbound: list[UnboundAction] = []
    for row in rows:
        action = find_action_in_row(row, action_labels)
        if action is None or action in assigned_actions or id(action) in excluded_ids:
            continue
        title, subtitle = _title_and_subtitle(row, action, action_labels)
        decision = catalogue.decide(title, subtitle=subtitle) if title is not None else None
        unbound.append(
            UnboundAction(
                action=action,
                row=row.text,
                title=title,
                key=decision.rule if decision is not None else None,
                card_box=_card_rect(row.boxes, snapshot),
                frame=snapshot,
            ),
        )
    return tuple(unbound)


@dataclass(frozen=True, slots=True)
class Roster:
    """The ordered result of reading one task surface."""

    entries: tuple[RosterEntry, ...]
    route: DiscoveryRoute | None = None
    catalogue_version: int | None = None
    default_deny_reason: str = DEFAULT_DENY_REASON
    surface_variant: Surface | None = None
    routes_taken: tuple[SurfaceRoute, ...] = ()
    refresh_attempted: bool = False
    variants_seen: tuple[Surface, ...] = ()
    visible_action_count: int = 0
    unassigned_action_count: int = 0
    """Visible actions no entry owns, including unrecovered split-failure orphans (#185)."""
    unbound_actions: tuple[UnboundAction, ...] = ()
    """Every visible task control no row could bind, with its card evidence.

    This is the explicit list behind ``unassigned_action_count``. A control is
    removed when any sampled frame binds it to the same card title or action
    box, so the list never reports an action the final roster can dispatch.
    """
    split_failures: tuple[RosterSplitFailure, ...] = ()
    scroll_count: int = 0
    scroll_attempts: int = 0
    scroll_limit_reached: bool = False
    scroll_surface_lost: bool = False
    scroll_surface_unconfirmed: bool = False
    scroll_start_unconfirmed: bool = False
    """Whether the downward scan never proved it started at the list's top.

    A sheet left scrolled by an earlier read or a row search can open at any
    position. Reading downward from there silently omits the rows above the
    first frame, so the read is not a full enumeration (#221). This is separate
    from ``scroll_surface_unconfirmed``: the surface can be open and still not
    be at its top.
    """
    unreadable_count: int = 0
    unreadable_cards: tuple[UnreadableCard, ...] = ()
    """Recognised titles whose card copy could not be read, with crop geometry."""
    card_structure_failures: int = 0
    card_structure_titles: tuple[str, ...] = ()
    card_structure_keys: tuple[str | None, ...] = ()
    """The catalogue key or deny rule that named each card failure, parallel to titles."""
    rotation_samples: int = 0
    """How many readable sheet reads this roster's night has seen."""
    rotation_agreeing_samples: int = 0
    """How many trailing samples added no new row; kept for the older report schema."""
    rotation_stable_samples: int = 0
    """How many trailing readable samples added no new catalogue family."""
    rotation_union_sizes: tuple[int, ...] = ()
    """The union's row count after each readable sample, in sample order (#165)."""
    rotation_growth: tuple[int, ...] = ()
    """How many new family identities each readable sample added, in sample order (#177)."""
    rotation_first_seen: tuple[tuple[str, int], ...] = ()
    """Each family identity and the 1-based sample in which it first appeared (#165)."""
    rotation_sample_families: tuple[tuple[str, ...], ...] = ()
    """The row identities each readable sample showed, in sample order (#165)."""
    rotation_stop_reason: str | None = None
    """Why sampling stopped: coverage reached, a sample bound, or an incomplete read."""
    rotation_growing_at_bound: bool = False
    """Whether the total-sample backstop stopped a union that was still growing (#177)."""
    rotation_sample_bound: int | None = None
    """The explicit limit on fresh coverage samples for this night."""
    rotation_stable: bool = False
    """Whether the trailing samples proved the union stopped growing; coverage is separate."""
    rotation_confirmed: bool = True
    """Whether the readable union covered every claimable family or legitimately settled one."""
    unread_families: tuple[str, ...] = ()
    """Catalogue families still claimable today that no read of this night showed."""
    no_more_rounds_families: tuple[str, ...] = ()
    """Families with a completion today that a complete sheet stopped offering (#181)."""
    offered_unclaimed_families: tuple[str, ...] = ()
    """Families the latest sheet still offered with a live action that was not claimed (#181)."""
    not_offered_families: tuple[FamilyEvidence, ...] = ()
    """Families absent for the configured threshold: dormant, not an incomplete read."""
    dormant_families: tuple[FamilyEvidence, ...] = ()
    """The subset of absent families whose dormancy this night relied on."""
    already_claimed_families: tuple[str, ...] = ()
    """Catalogue families already completed today that no read of this night showed."""
    reconciled_families: tuple[str, ...] = ()
    """Families whose stored count was raised by a claimed badge on the sheet (#193)."""
    confirmed_claims: tuple[str, ...] = ()
    """Families whose actionless card has positive claim evidence (#195).

    Evidence is a recognised drawn check in the card, or the same family read
    without an action in two readable samples. A title and subtitle with no
    control is a partial render, not a settlement, until one of those holds.
    """
    withdrawn_families: tuple[str, ...] = ()
    """Families whose sheet settlement a later live action refuted (#195)."""
    settled_families: tuple[str, ...] = ()
    """Day-state identities (keys or deny rules) that can no longer dispatch (#171)."""
    inline_summary: bool = False
    """Whether this read is the new four-row `Daily coins` summary (issue #183).

    The summary is an entry point, never a dispatch source: its rows were
    dispatched in the measured run and both executors failed because the rows
    were not task surfaces.
    """
    day_refresh_proved: bool | None = None
    """Whether the first run of the day proved its frame post-refresh (#178)."""
    day_refresh_evidence: str | None = None
    """The evidence that proved the day-boundary reload, if any."""
    day_refresh_detail: str | None = None
    """The operator-facing sentence for the day-boundary reload."""
    day_refresh_blocked: bool = False
    """Whether an unproved all-claimed frame was refused as today's roster (#178)."""

    def __post_init__(self) -> None:
        object.__setattr__(self, 'entries', tuple(self.entries))
        object.__setattr__(self, 'routes_taken', tuple(self.routes_taken))
        object.__setattr__(self, 'variants_seen', tuple(self.variants_seen))
        object.__setattr__(self, 'unbound_actions', tuple(self.unbound_actions))
        object.__setattr__(self, 'unreadable_cards', tuple(self.unreadable_cards))
        object.__setattr__(self, 'split_failures', tuple(self.split_failures))
        object.__setattr__(self, 'card_structure_titles', tuple(self.card_structure_titles))
        object.__setattr__(self, 'card_structure_keys', tuple(self.card_structure_keys))
        object.__setattr__(self, 'rotation_union_sizes', tuple(self.rotation_union_sizes))
        object.__setattr__(self, 'rotation_growth', tuple(self.rotation_growth))
        object.__setattr__(self, 'rotation_first_seen', tuple(self.rotation_first_seen))
        object.__setattr__(
            self,
            'rotation_sample_families',
            tuple(tuple(families) for families in self.rotation_sample_families),
        )
        object.__setattr__(self, 'unread_families', tuple(self.unread_families))
        object.__setattr__(self, 'no_more_rounds_families', tuple(self.no_more_rounds_families))
        object.__setattr__(self, 'offered_unclaimed_families', tuple(self.offered_unclaimed_families))
        object.__setattr__(self, 'not_offered_families', tuple(self.not_offered_families))
        object.__setattr__(self, 'dormant_families', tuple(self.dormant_families))
        object.__setattr__(self, 'already_claimed_families', tuple(self.already_claimed_families))
        object.__setattr__(self, 'reconciled_families', tuple(self.reconciled_families))
        object.__setattr__(self, 'confirmed_claims', tuple(self.confirmed_claims))
        object.__setattr__(self, 'withdrawn_families', tuple(self.withdrawn_families))
        object.__setattr__(self, 'settled_families', tuple(self.settled_families))
        marker_claims = tuple(
            entry.key
            for entry in self.entries
            if entry.claimed and entry.key is not None and entry.dispatch_target is None
        )
        object.__setattr__(
            self,
            'confirmed_claims',
            tuple(dict.fromkeys((*self.confirmed_claims, *marker_claims))),
        )
        failures, titles, keys = _reconcile_card_structure(
            self.entries,
            self.card_structure_titles,
            self.card_structure_keys,
            self.card_structure_failures,
            self.settled_families,
        )
        object.__setattr__(self, 'card_structure_failures', failures)
        object.__setattr__(self, 'card_structure_titles', titles)
        object.__setattr__(self, 'card_structure_keys', keys)
        failure_titles = {normalize(title) for title in titles}
        failure_keys = {key for key in keys if key is not None}
        object.__setattr__(
            self,
            'unreadable_cards',
            tuple(
                card
                for card in self.unreadable_cards
                if normalize(card.title) in failure_titles or (card.key is not None and card.key in failure_keys)
            ),
        )
        split_failures = _merge_split_failures(self.split_failures)
        split_failures = _attribute_split_actions(self.entries, split_failures)
        split_failures = _settle_split_attributions(self.entries, split_failures, self.settled_families)
        entries = _withhold_split_actions(self.entries, split_failures)
        object.__setattr__(self, 'entries', entries)
        object.__setattr__(self, 'split_failures', split_failures)
        unbound = _reconcile_unbound_actions(entries, self.unbound_actions)
        object.__setattr__(self, 'unbound_actions', unbound)
        orphaned = len({_split_failure_identity(failure) for failure in split_failures if not failure.recovered})
        if orphaned > self.unassigned_action_count:
            # An unrecovered split owns an action no row can be shown to own.
            # A merged frame can otherwise restore the action elsewhere and
            # recompute this count to zero, contradicting the failure beside it.
            object.__setattr__(self, 'unassigned_action_count', orphaned)
        if len(unbound) > self.unassigned_action_count:
            # The explicit unbound list and the count must tell the same story:
            # a visible control with no row is never silently dropped.
            object.__setattr__(self, 'unassigned_action_count', len(unbound))
        _assert_roster_consistent(self)

    @property
    def tasks(self) -> tuple[RosterEntry, ...]:
        """Alias for :attr:`entries`."""
        return self.entries

    @property
    def count(self) -> int:
        """How many task rows the surface showed."""
        return len(self.entries)

    @property
    def empty(self) -> bool:
        """Whether no task row was found."""
        return not self.entries

    @property
    def nothing_available(self) -> bool:
        """Whether the surface showed no row that can be dispatched.

        A sheet whose rows are all already claimed still carries a readable
        roster, but it has no work to offer. That is a valid empty day, not a
        failed read, so this is deliberately about dispatchable rows rather than
        about ``entries`` being empty.
        """
        return not self.dispatchable_entries

    @property
    def status(self) -> RosterStatus:
        """``available`` or ``nothing available``, ready for a report."""
        return RosterStatus.NOTHING_AVAILABLE if self.nothing_available else RosterStatus.AVAILABLE

    @property
    def allowed_entries(self) -> tuple[RosterEntry, ...]:
        """Every row the catalogue allows, in reading order."""
        return tuple(entry for entry in self.entries if entry.allowed)

    @property
    def denied_entries(self) -> tuple[RosterEntry, ...]:
        """Every refused or unrecognised row, in reading order."""
        return tuple(entry for entry in self.entries if entry.denied)

    @property
    def unrecognised_entries(self) -> tuple[RosterEntry, ...]:
        """Every row the catalogue did not name, in reading order.

        A row refused by an explicit deny rule is not here: it is recognised
        and refused, not an unknown family.
        """
        return tuple(entry for entry in self.entries if entry.unrecognised)

    @property
    def unrecognised_tasks(self) -> tuple[UnrecognisedTask, ...]:
        """The unknown-family records ready for the run's event and crop."""
        return tuple(task for entry in self.unrecognised_entries if (task := entry.unrecognised_task()) is not None)

    @property
    def unknown_families(self) -> tuple[str, ...]:
        """The reconstructed labels of the unknown rows, in reading order."""
        return tuple(entry.title for entry in self.unrecognised_entries)

    @property
    def dispatchable_entries(self) -> tuple[RosterEntry, ...]:
        """Every row that is both allowed and has an action to tap.

        A read of the new inline summary has no dispatchable rows even when its
        lines carry an action: the surface is an entry point (issue #183).
        """
        if self.inline_summary:
            return ()
        return tuple(entry for entry in self.entries if entry.dispatchable)

    @property
    def claimed_entries(self) -> tuple[RosterEntry, ...]:
        """Every row that was read from its card and is already claimed."""
        return tuple(entry for entry in self.entries if entry.claimed)

    @property
    def allowed(self) -> tuple[RosterEntry, ...]:
        """Alias for :attr:`allowed_entries`."""
        return self.allowed_entries

    @property
    def denied(self) -> tuple[RosterEntry, ...]:
        """Alias for :attr:`denied_entries`."""
        return self.denied_entries

    @property
    def titles(self) -> tuple[str, ...]:
        """The row titles in reading order."""
        return tuple(entry.title for entry in self.entries)

    @property
    def settled_split_failures(self) -> tuple[RosterSplitFailure, ...]:
        """Unrecovered splits whose attributed row can never dispatch (#191)."""
        return tuple(failure for failure in self.split_failures if not failure.recovered and failure.settled)

    @property
    def blocking_split_failures(self) -> tuple[RosterSplitFailure, ...]:
        """Unrecovered splits that still leave an action ambiguous on live work."""
        return tuple(failure for failure in self.split_failures if failure.blocking)

    @property
    def blocking_unassigned_action_count(self) -> int:
        """Unassigned actions that are not just a settled split's withheld control."""
        settled_orphans = len({_split_failure_identity(failure) for failure in self.settled_split_failures})
        return max(0, self.unassigned_action_count - settled_orphans)

    @property
    def enumeration_complete(self) -> bool:
        """Whether the boost sheet was read to its last row without a bad card (#181).

        This is the read's own proof, not the night's: rotation coverage and the
        day state are separate questions. A successful scroll read is required:
        a single top-of-sheet frame cannot prove the rows below the fold are
        absent. An unreadable row, an unassigned GO, a lost surface, the scroll
        bound, or the empty-list load fault likewise means the union is not a
        complete enumeration and absence proves nothing.
        """
        return (
            self.surface_variant is Surface.BOOST_PAGE
            and self.scroll_attempts > 0
            and self.unreadable_count == 0
            and self.card_structure_failures == 0
            and self.blocking_unassigned_action_count == 0
            and not self.scroll_limit_reached
            and not self.scroll_surface_lost
            and not self.scroll_surface_unconfirmed
            and not self.scroll_start_unconfirmed
            and not self.day_refresh_blocked
            and not self.blocking_split_failures
        )

    @property
    def incomplete(self) -> bool:
        """Whether the frame proves at least one task row was not enumerated."""
        return (
            self.surface_variant is Surface.NON_APP
            # The coin page rendered but named no task row: that is the same
            # load fault the dry run reports as surface_rows_incomplete, not
            # positive evidence that the day has no work.
            or self.surface_variant is Surface.ROWS_ABSENT
            or self.unreadable_count > 0
            or self.card_structure_failures > 0
            or self.blocking_unassigned_action_count > 0
            or self.scroll_limit_reached
            or self.scroll_surface_lost
            or self.scroll_surface_unconfirmed
            or self.scroll_start_unconfirmed
            or not self.rotation_confirmed
            or bool(self.unread_families)
            or self.inline_summary
            or self.day_refresh_blocked
            or bool(self.blocking_split_failures)
        )

    @property
    def warning(self) -> str | None:
        """The operator-facing sanity warning, or ``None`` for a clean read.

        A count mismatch and an unrecovered title can be true at once; report
        both rather than letting the first hide the second. A recovered split is
        still named, because the next frame may not be recoverable.
        """
        problems: list[str] = []
        if self.surface_variant is Surface.ROWS_ABSENT and not self.entries:
            problems.append('the coin page rendered but named no task row')
        if self.blocking_unassigned_action_count:
            button_count = f'{self.visible_action_count} visible GO button(s)'
            if self.scroll_attempts:
                button_count = f'{self.visible_action_count} GO button(s) across {self.scroll_attempts + 1} frame(s)'
            problems.append(
                f'{button_count} but {self.blocking_unassigned_action_count} task action(s) were not enumerated'
            )
        if self.unreadable_count:
            problems.append(f'{self.unreadable_count} task row(s) had no readable title and were not counted')
        if self.card_structure_failures:
            subject = (
                ', '.join(repr(title) for title in self.card_structure_titles)
                if self.card_structure_titles
                else f'{self.card_structure_failures} task title(s)'
            )
            problems.append(f'{subject} had no readable card structure and were not counted')
        unrecovered = len(self.blocking_split_failures)
        if unrecovered:
            problems.append(f'{unrecovered} known task title(s) could not be split from another row')
        for failure in self.split_failures:
            if failure.attributed_to is not None:
                status = '' if failure.attribution is None else f' ({failure.attribution})'
                problems.append(
                    f"{failure.title!r}'s shared action was found on the "
                    f'{failure.attributed_to!r} row and withheld from dispatch{status}'
                )
            elif failure.settlement == 'settled_by_attribution':
                problems.append(
                    f"{failure.title!r}'s shared action was withheld for the settled family "
                    f'{failure.attributed_key!r} (settled)'
                )
            elif not failure.recovered:
                owner = failure.container_title or failure.title
                if failure.settlement == 'settled_by_container':
                    problems.append(
                        f"{failure.title!r}'s shared action was withheld on a refused container (settled): {owner!r}"
                    )
                elif failure.settlement == 'settled_by_title':
                    problems.append(
                        f"{failure.title!r}'s shared action was withheld on a refused title (settled): {owner!r}"
                    )
                else:
                    problems.append(
                        f"{failure.title!r}'s shared action was withheld on an allowed row (blocking): {owner!r}"
                    )
        if self.scroll_limit_reached:
            problems.append(
                f'the boost list was still changing after {self.scroll_count} revealing scroll(s); '
                'more rows may exist below the fold'
            )
        if self.scroll_surface_lost:
            problems.append('the boost surface was left during scrolling; the row set is incomplete')
        if self.scroll_surface_unconfirmed:
            problems.append('the Coins boost list did not prove it was open before its rows were read')
        if self.scroll_start_unconfirmed:
            problems.append(
                'the Coins boost list did not prove it was at the top before the downward read; '
                'rows above the scan may be unread'
            )
        if not self.rotation_confirmed:
            problems.append(
                'the Coins boost sheet never confirmed a stable, fully readable union; '
                'a single rotation sample is not proof the night is finished'
            )
        if self.unread_families:
            problems.append(
                'catalogue families still claimable today were not seen in any read: '
                + ', '.join(repr(key) for key in self.unread_families)
            )
        if self.day_refresh_blocked:
            problems.append(
                'the first frame of the day could not be proved post-refresh; '
                'an all-claimed frame is not treated as an empty day'
            )
        if self.inline_summary:
            problems.append(
                'the coin page showed the four-row Daily coins summary; it is an entry point, '
                'not a dispatch source, so the list must come from the Earn more coins sheet'
            )
        if problems:
            return '; '.join(problems)
        if self.split_failures:
            return f'{len(self.split_failures)} split failure(s) were recovered'
        return None

    @property
    def message(self) -> str:
        """The one-line status a report can print."""
        return self.status.value

    def as_dict(self) -> dict[str, object]:
        """Render the whole catalogue snapshot for the run report."""
        return {
            'route': self.route.value if self.route is not None else None,
            'surface_variant': self.surface_variant.value if self.surface_variant is not None else None,
            'routes_taken': [route.value for route in self.routes_taken],
            'refresh_attempted': self.refresh_attempted,
            'variants_seen': [variant.value for variant in self.variants_seen],
            'status': self.status.value,
            'count': self.count,
            'allowed_count': len(self.allowed_entries),
            'denied_count': len(self.denied_entries),
            'unrecognised_count': len(self.unrecognised_entries),
            'unrecognised_tasks': [task.as_dict() for task in self.unrecognised_tasks],
            'unknown_families': list(self.unknown_families),
            'dispatchable_count': len(self.dispatchable_entries),
            'claimed_count': len(self.claimed_entries),
            'nothing_available': self.nothing_available,
            'visible_action_count': self.visible_action_count,
            'unassigned_action_count': self.unassigned_action_count,
            'blocking_unassigned_action_count': self.blocking_unassigned_action_count,
            'scroll_count': self.scroll_count,
            'scroll_attempts': self.scroll_attempts,
            'scroll_limit_reached': self.scroll_limit_reached,
            'scroll_surface_lost': self.scroll_surface_lost,
            'scroll_surface_unconfirmed': self.scroll_surface_unconfirmed,
            'scroll_start_unconfirmed': self.scroll_start_unconfirmed,
            'unreadable_count': self.unreadable_count,
            'unbound_actions': [action.as_dict() for action in self.unbound_actions],
            'unreadable_cards': [card.as_dict() for card in self.unreadable_cards],
            'card_structure_failures': self.card_structure_failures,
            'card_structure_titles': list(self.card_structure_titles),
            'reconciled_families': list(self.reconciled_families),
            'settled_families': list(self.settled_families),
            'inline_summary': self.inline_summary,
            'day_refresh': {
                'proved': self.day_refresh_proved,
                'evidence': self.day_refresh_evidence,
                'detail': self.day_refresh_detail,
                'blocked': self.day_refresh_blocked,
            },
            'incomplete': self.incomplete,
            'warning': self.warning,
            'rotation': {
                'samples': self.rotation_samples,
                'agreeing_samples': self.rotation_agreeing_samples,
                'stable_samples': self.rotation_stable_samples,
                'union_sizes': list(self.rotation_union_sizes),
                'growth': list(self.rotation_growth),
                'first_seen': dict(self.rotation_first_seen),
                'sample_families': [list(families) for families in self.rotation_sample_families],
                'stopping_reason': self.rotation_stop_reason,
                'growing_at_bound': self.rotation_growing_at_bound,
                'sample_bound': self.rotation_sample_bound,
                'stable': self.rotation_stable,
                'confirmed': self.rotation_confirmed,
                'unread_families': list(self.unread_families),
                'no_more_rounds_families': list(self.no_more_rounds_families),
                'offered_unclaimed_families': list(self.offered_unclaimed_families),
                'family_states': {
                    'offered_unclaimed': list(self.offered_unclaimed_families),
                    'no_more_rounds': list(self.no_more_rounds_families),
                    'never_seen': list(self.unread_families),
                },
                'not_offered': [family.as_dict() for family in self.not_offered_families],
                'not_offered_families': [family.key for family in self.not_offered_families],
                'dormant_families': [family.as_dict() for family in self.dormant_families],
                'already_claimed_families': list(self.already_claimed_families),
                'reconciled_families': list(self.reconciled_families),
                'confirmed_claims': list(self.confirmed_claims),
                'withdrawn_families': list(self.withdrawn_families),
            },
            'split_failures': [failure.as_dict() for failure in self.split_failures],
            'catalogue': {
                'version': self.catalogue_version,
                'default_deny_reason': self.default_deny_reason,
            },
            'entries': [entry.as_dict() for entry in self.entries],
        }


def _assert_roster_consistent(roster: Roster) -> None:
    """Reject a roster whose failure count contradicts its named titles.

    Reconciliation already removes a named title that was read as a row before
    this runs (#155). The assertion guards the remaining invariant: every named
    failure is included in the count the summary prints.
    """
    assert roster.card_structure_failures >= len(roster.card_structure_titles), (
        f'{roster.card_structure_failures} failure(s) do not cover {len(roster.card_structure_titles)} named title(s)'
    )
    if any(not failure.recovered for failure in roster.split_failures):
        # A split failure whose action could not be assigned to its own card is
        # exactly the action the sanity count exists to report. The two fields
        # contradicting each other hid a swallowed GO in the 2026-11-29 run.
        assert roster.unassigned_action_count > 0, (
            'an unrecovered split failure left an action unassigned, '
            f'but unassigned_action_count is {roster.unassigned_action_count}'
        )


@dataclass(frozen=True, slots=True)
class RosterRow:
    """One row as the observation log records it.

    ``key`` is the catalogue key when the row is allowed and ``None`` when it is
    refused. ``badge`` is the progress text exactly as OCR read it. A candidate
    is a row refused by the default-deny rule (``unrecognised``): its raw label
    and subtitle are kept so the next catalogue revision can be built from real
    observations, but its ``dispatch_target`` is always ``None``.
    """

    label: str
    subtitle: str | None
    key: str | None
    category: TaskCategory | None
    badge: str | None
    decision: DecisionKind
    reason: str | None
    action: str | None
    dispatch_target: tuple[float, float] | None = None
    candidate: bool = False
    claimed: bool = False

    @classmethod
    def from_entry(cls, entry: RosterEntry) -> RosterRow:
        """Project a roster entry onto the log's stable, small shape."""
        return cls(
            label=entry.title,
            subtitle=entry.subtitle,
            key=entry.key,
            category=entry.category,
            badge=entry.progress_text,
            decision=entry.kind,
            reason=entry.reason,
            action=entry.action.text if entry.action is not None else None,
            dispatch_target=entry.dispatch_target.center if entry.dispatch_target is not None else None,
            candidate=entry.key is None and entry.rule is None,
            claimed=entry.claimed,
        )

    @property
    def identity(self) -> str:
        """The diff key: catalogue key when known, normalised label otherwise."""
        return self.key if self.key is not None else normalize(self.label)

    def as_dict(self) -> dict[str, object]:
        """Render one log row without giving a refused row a tap target."""
        return {
            'key': self.key,
            'label': self.label,
            'subtitle': self.subtitle,
            'badge': self.badge,
            'decision': self.decision.value,
            'reason': self.reason,
            'action': self.action,
            'candidate': self.candidate,
            'claimed': self.claimed,
            'dispatch_target': list(self.dispatch_target) if self.dispatch_target is not None else None,
        }


@dataclass(frozen=True, slots=True)
class RosterChange:
    """One before -> after change on a row that exists in both observations."""

    identity: str
    key: str | None
    label: str
    before: str | None
    after: str | None

    def as_dict(self) -> dict[str, object]:
        """Render the change for the JSONL line."""
        return {
            'key': self.key,
            'label': self.label,
            'before': self.before,
            'after': self.after,
        }


@dataclass(frozen=True, slots=True)
class RosterDiff:
    """What changed between two roster observations."""

    added: tuple[RosterRow, ...] = ()
    removed: tuple[RosterRow, ...] = ()
    progress_moved: tuple[RosterChange, ...] = ()
    action_changed: tuple[RosterChange, ...] = ()
    candidates: tuple[RosterRow, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, 'added', tuple(self.added))
        object.__setattr__(self, 'removed', tuple(self.removed))
        object.__setattr__(self, 'progress_moved', tuple(self.progress_moved))
        object.__setattr__(self, 'action_changed', tuple(self.action_changed))
        object.__setattr__(self, 'candidates', tuple(self.candidates))

    @property
    def changed(self) -> bool:
        """Whether anything at all differs from the previous observation."""
        return any((self.added, self.removed, self.progress_moved, self.action_changed, self.candidates))

    def as_dict(self) -> dict[str, object]:
        """Render the diff for the JSONL line."""
        return {
            'added': [row.as_dict() for row in self.added],
            'removed': [row.as_dict() for row in self.removed],
            'progress_moved': [change.as_dict() for change in self.progress_moved],
            'action_changed': [change.as_dict() for change in self.action_changed],
            'candidates': [row.as_dict() for row in self.candidates],
        }


@dataclass(frozen=True, slots=True)
class RosterObservation:
    """One capture of the task surface and its diff against the previous one.

    ``rows`` is the roster currently in force. A failed observation keeps the
    previous rows and records ``error`` instead of ending the walk. ``roster``
    carries the full typed value for the next observation; it is deliberately
    not serialised, because ``rows`` is the smaller durable record.
    """

    sequence: int
    timestamp: datetime
    rows: tuple[RosterRow, ...]
    diff: RosterDiff = field(default_factory=RosterDiff)
    surface_variant: Surface | None = None
    error: str | None = None
    cap_reached: bool = False
    roster: Roster | None = field(default=None, compare=False, repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, 'rows', tuple(self.rows))

    @property
    def failed(self) -> bool:
        """Whether the capture could not be read and the previous roster stands."""
        return self.error is not None

    @property
    def candidates(self) -> tuple[RosterRow, ...]:
        """Every unrecognised row in this observation, not only the new ones."""
        return tuple(row for row in self.rows if row.candidate)

    @property
    def added(self) -> tuple[RosterRow, ...]:
        """Rows that were not in the previous observation."""
        return self.diff.added

    @property
    def removed(self) -> tuple[RosterRow, ...]:
        """Rows that the previous observation had and this one does not."""
        return self.diff.removed

    def as_dict(self) -> dict[str, object]:
        """Render one durable ``roster.jsonl`` line."""
        record: dict[str, object] = {
            'schema': ROSTER_OBSERVATION_SCHEMA,
            'observation_seq': self.sequence,
            'timestamp': self.timestamp.isoformat(),
            'surface_variant': self.surface_variant.value if self.surface_variant is not None else None,
            'error': self.error,
            'cap_reached': self.cap_reached,
            'rows': [row.as_dict() for row in self.rows],
            'diff': self.diff.as_dict(),
        }
        if self.roster is not None and (self.roster.incomplete or self.roster.split_failures):
            record['roster_diagnostics'] = {
                'visible_action_count': self.roster.visible_action_count,
                'unassigned_action_count': self.roster.unassigned_action_count,
                'blocking_unassigned_action_count': self.roster.blocking_unassigned_action_count,
                'scroll_count': self.roster.scroll_count,
                'scroll_attempts': self.roster.scroll_attempts,
                'scroll_limit_reached': self.roster.scroll_limit_reached,
                'scroll_surface_lost': self.roster.scroll_surface_lost,
                'scroll_surface_unconfirmed': self.roster.scroll_surface_unconfirmed,
                'scroll_start_unconfirmed': self.roster.scroll_start_unconfirmed,
                'unreadable_count': self.roster.unreadable_count,
                'incomplete': self.roster.incomplete,
                'warning': self.roster.warning,
                'split_failures': [failure.as_dict() for failure in self.roster.split_failures],
            }
        return record


def diff_rosters(
    previous: Roster | None,
    current: Roster,
    *,
    known_candidates: Collection[str] = (),
) -> RosterDiff:
    """Diff two rosters by catalogue key, falling back to the normalised label.

    Added and removed rows keep their full log row, so a removal carries its
    label, subtitle and previous progress badge. Progress and action changes
    carry the before -> after values. An unrecognised row is a *candidate* only
    the first time it is seen in a run; ``known_candidates`` lets the observer
    enforce "reported once per run" without losing it from ``rows``.
    """
    before = _rows_by_identity(previous)
    after = _rows_by_identity(current)
    added = tuple(row for identity, row in after.items() if identity not in before)
    removed = tuple(row for identity, row in before.items() if identity not in after)
    progress_moved: list[RosterChange] = []
    action_changed: list[RosterChange] = []

    for identity, row in after.items():
        old = before.get(identity)
        if old is None:
            continue
        if _progress_key(old.badge) != _progress_key(row.badge):
            progress_moved.append(
                RosterChange(
                    identity=identity,
                    key=row.key,
                    label=row.label,
                    before=old.badge,
                    after=row.badge,
                ),
            )
        if _action_key(old.action) != _action_key(row.action):
            action_changed.append(
                RosterChange(
                    identity=identity,
                    key=row.key,
                    label=row.label,
                    before=old.action,
                    after=row.action,
                ),
            )

    known = set(known_candidates)
    candidates = tuple(row for row in after.values() if row.candidate and row.identity not in known)
    return RosterDiff(
        added=added,
        removed=removed,
        progress_moved=tuple(progress_moved),
        action_changed=tuple(action_changed),
        candidates=candidates,
    )


def observe_roster(
    source: CaptureSource | Snapshot,
    catalogue: TaskCatalogue,
    *,
    previous: Roster | None = None,
    sequence: int = 1,
    timestamp: datetime | None = None,
    surface_variant: Surface | None = None,
    known_candidates: Collection[str] = (),
    action_labels: Sequence[str] = DEFAULT_ACTION_LABELS,
    settled_families: Collection[str] = (),
    route: DiscoveryRoute | None = None,
    roster: Roster | None = None,
    logger: logging.Logger | None = None,
) -> RosterObservation:
    """Capture, classify and read one fresh roster, then diff it.

    ``source`` is the capture seam (a callable or an object with ``capture``) or
    an already captured :class:`Snapshot`. The current frame is read with
    :func:`enumerate_roster` unless the caller has already scrolled and merged
    the list, in which case ``roster`` is that whole-list read. No navigation is
    attempted here, because the task executor has already returned the app to the
    task surface. A loading page, a popup, the redeem interstitial or an
    ``UNKNOWN`` surface is a failed observation: it is recorded with ``error`` and
    the *previous* roster is kept, so one bad frame never ends the walk.
    """
    if sequence < 1:
        raise ValueError(f'sequence must be positive, got {sequence!r}')
    stamp = timestamp if timestamp is not None else datetime.now(UTC)
    variant = surface_variant
    try:
        snapshot = source if isinstance(source, Snapshot) else _capture(source)
        classification = classify(snapshot)
        if variant is None:
            variant = classify_surface(snapshot)
        problem = _observation_problem(classification.state, variant)
        if problem is not None:
            raise _ObservationFailure(problem)
        if (
            previous is not None
            and previous.entries
            and previous.surface_variant is not None
            and variant is not None
            and _surface_family(variant) != _surface_family(previous.surface_variant)
        ):
            raise _ObservationFailure(
                f'the surface changed from {previous.surface_variant.value} to {variant.value}; '
                'the previous roster is kept',
            )
        current = (
            roster
            if roster is not None
            else enumerate_roster(
                snapshot,
                catalogue,
                route=route if route is not None else (previous.route if previous is not None else None),
                action_labels=action_labels,
                settled_families=settled_families,
            )
        )
        settled = tuple(dict.fromkeys((*current.settled_families, *settled_families)))
        current = replace(current, surface_variant=variant, settled_families=settled)
    except (OcrError, OSError, SnapshotError, StateTimeout, _ObservationFailure) as exc:
        rows = _rows_of(previous)
        observation = RosterObservation(
            sequence=sequence,
            timestamp=stamp,
            rows=rows,
            surface_variant=variant,
            error=f're-enumeration failed: {exc}',
            roster=previous,
        )
        _log_observation(logger, observation)
        return observation

    rows = tuple(RosterRow.from_entry(entry) for entry in current.entries)
    observation = RosterObservation(
        sequence=sequence,
        timestamp=stamp,
        rows=rows,
        diff=diff_rosters(previous, current, known_candidates=known_candidates),
        surface_variant=variant,
        roster=current,
    )
    _log_observation(logger, observation)
    return observation


def _log_run_id(run_id: str) -> str:
    """Keep the log inside ``<runs_dir>/<run_id>``; no path escapes."""
    cleaned = run_id.strip()
    if not cleaned or cleaned in {'.', '..'} or Path(cleaned).name != cleaned or '/' in cleaned or '\\' in cleaned:
        raise ValueError(f'run id must be a single path component: {run_id!r}')
    return cleaned


class RosterLog:
    """Append-only ``roster.jsonl`` in one run directory.

    One JSON object per line, opened in append mode and fsynced: an observation
    is never rewritten, so the file accumulates across a run and stays greppable
    with ordinary line tools. Reading it back reconstructs the exact sequence.
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    @classmethod
    def for_run(cls, runs_dir: str | Path, run_id: str) -> RosterLog:
        """The log at ``<runs_dir>/<run_id>/roster.jsonl``."""
        return cls(Path(runs_dir) / _log_run_id(run_id) / ROSTER_LOG_NAME)

    @classmethod
    def from_environment(
        cls,
        environment: Mapping[str, str] | None = None,
        *,
        run_id: str,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> RosterLog:
        """Use the container's ``AECOINS_RUNS_DIR``, falling back to ``runs/``."""
        env = os.environ if environment is None else environment
        root = env.get('AECOINS_RUNS_DIR', '').strip() or 'runs'
        identifier = (run_id or '').strip() or clock().strftime('%Y%m%dT%H%M%SZ')
        return cls.for_run(root, identifier)

    def append(self, observation: RosterObservation) -> Path:
        """Append one line and fsync it; raise :class:`RosterLogError` on failure."""
        line = json.dumps(observation.as_dict(), ensure_ascii=False, separators=(',', ':'), sort_keys=True)
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open('a', encoding='utf-8') as stream:
                stream.write(line + '\n')
                stream.flush()
                os.fsync(stream.fileno())
        except OSError as exc:
            raise RosterLogError(f'could not append {self.path}: {exc}') from exc
        return self.path

    def read(self) -> tuple[dict[str, Any], ...]:
        """Read every valid JSONL record back, in file order."""
        try:
            text = self.path.read_text(encoding='utf-8')
        except FileNotFoundError:
            return ()
        except OSError as exc:
            raise RosterLogError(f'could not read {self.path}: {exc}') from exc

        records: list[dict[str, Any]] = []
        for number, line in enumerate(text.splitlines(), start=1):
            if not line.strip():
                continue
            try:
                payload = json.loads(line)
            except json.JSONDecodeError as exc:
                raise RosterLogError(f'{self.path}:{number} is not valid JSON: {exc}') from exc
            if not isinstance(payload, dict):
                raise RosterLogError(f'{self.path}:{number} is not a JSON object')
            records.append(cast(dict[str, Any], payload))
        return tuple(records)


class RosterObserver:
    """Stateful observer: one re-enumeration per completion, capped per run.

    The run loop calls :meth:`observe` exactly once after each completed task
    and once more at the end. A failed observation is appended to the log but
    leaves :attr:`roster` unchanged, so the next task is still dispatched from
    the last readable roster. Once ``max_observations`` is reached, one final
    ``cap_reached`` line explains the stop; later calls neither capture nor log.
    """

    def __init__(
        self,
        catalogue: TaskCatalogue,
        *,
        previous: Roster | None = None,
        log: RosterLog | None = None,
        max_observations: int = DEFAULT_OBSERVATION_CAP,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        action_labels: Sequence[str] = DEFAULT_ACTION_LABELS,
        settled_families: Callable[[], Collection[str]] | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        if max_observations < 1:
            raise ValueError(f'max_observations must be positive, got {max_observations!r}')
        self.catalogue = catalogue
        self.log = log
        self.max_observations = max_observations
        self._clock = clock
        self._action_labels = tuple(action_labels)
        self._settled_families = settled_families
        self._logger = logger if logger is not None else logging.getLogger(__name__)
        self._roster = previous
        self._sequence = 0
        self._observations: list[RosterObservation] = []
        self._seen_candidates: set[str] = set()
        self._cap_observation: RosterObservation | None = None

    @classmethod
    def from_environment(
        cls,
        catalogue: TaskCatalogue,
        *,
        run_id: str | None = None,
        environment: Mapping[str, str] | None = None,
        previous: Roster | None = None,
        log: RosterLog | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        action_labels: Sequence[str] = DEFAULT_ACTION_LABELS,
        settled_families: Callable[[], Collection[str]] | None = None,
        logger: logging.Logger | None = None,
    ) -> RosterObserver:
        """Build the observer from the container's run directory and task caps."""
        env = os.environ if environment is None else environment
        identifier = (run_id or '').strip() or clock().strftime('%Y%m%dT%H%M%SZ')
        observer_log = log if log is not None else RosterLog.from_environment(env, run_id=identifier)
        return cls(
            catalogue,
            previous=previous,
            log=observer_log,
            max_observations=_cap_from_environment(env),
            clock=clock,
            action_labels=action_labels,
            settled_families=settled_families,
            logger=logger,
        )

    @property
    def observations(self) -> tuple[RosterObservation, ...]:
        """Every logged observation this run, oldest first (the cap line excluded)."""
        return tuple(self._observations)

    @property
    def roster(self) -> Roster | None:
        """The roster currently in force: the last readable observation."""
        return self._roster

    @property
    def sequence(self) -> int:
        """How many observations have been made (the cap line excluded)."""
        return self._sequence

    @property
    def cap_reached(self) -> bool:
        """Whether the per-run re-enumeration cap has been reported."""
        return self._cap_observation is not None

    @property
    def candidates(self) -> tuple[RosterRow, ...]:
        """Every distinct unrecognised row seen this run, in first-seen order."""
        seen: dict[str, RosterRow] = {}
        for observation in self._observations:
            for row in observation.candidates:
                seen.setdefault(row.identity, row)
        return tuple(seen.values())

    def observe(
        self,
        source: CaptureSource | Snapshot,
        *,
        route: DiscoveryRoute | None = None,
        roster: Roster | None = None,
        timestamp: datetime | None = None,
    ) -> RosterObservation:
        """Take the next observation, or report the cap without capturing."""
        if len(self._observations) >= self.max_observations:
            return self._report_cap(timestamp)
        settled = () if self._settled_families is None else self._settled_families()
        observation = observe_roster(
            source,
            self.catalogue,
            previous=self._roster,
            sequence=self._sequence + 1,
            timestamp=timestamp if timestamp is not None else self._clock(),
            known_candidates=self._seen_candidates,
            action_labels=self._action_labels,
            settled_families=settled,
            route=route,
            roster=roster,
            logger=self._logger,
        )
        self._sequence += 1
        self._observations.append(observation)
        self._write(observation)
        if observation.roster is not None:
            self._roster = observation.roster
        self._seen_candidates.update(row.identity for row in observation.diff.candidates)
        return observation

    def _report_cap(self, timestamp: datetime | None) -> RosterObservation:
        if self._cap_observation is not None:
            return self._cap_observation
        observation = RosterObservation(
            sequence=self._sequence + 1,
            timestamp=timestamp if timestamp is not None else self._clock(),
            rows=_rows_of(self._roster),
            surface_variant=None,
            cap_reached=True,
            roster=self._roster,
        )
        self._cap_observation = observation
        self._write(observation)
        _log_observation(self._logger, observation)
        return observation

    def _write(self, observation: RosterObservation) -> None:
        if self.log is None:
            return
        try:
            self.log.append(observation)
        except RosterLogError as exc:
            # A run artifact failure must not end the walk; the in-memory
            # observation still advances the roster and the cap.
            _log_observation(self._logger, observation, note=f'roster log write failed: {exc}')


def read_roster_log(path: str | Path) -> tuple[dict[str, Any], ...]:
    """Read one ``roster.jsonl`` file back into its observation dictionaries."""
    return RosterLog(path).read()


def _progress_key(badge: str | None) -> object:
    """Compare parsed badges so OCR spacing is not a progress change."""
    if badge is None:
        return None
    parsed = parse_progress_badge(badge)
    return parsed if parsed is not None else badge


def _action_key(action: str | None) -> str | None:
    """Compare actions case/punctuation-insensitively; log the raw text."""
    return normalize(action) if action is not None else None


def _rows_by_identity(roster: Roster | None) -> dict[str, RosterRow]:
    rows: dict[str, RosterRow] = {}
    if roster is None:
        return rows
    for entry in roster.entries:
        row = RosterRow.from_entry(entry)
        rows.setdefault(row.identity, row)
    return rows


def _rows_of(roster: Roster | None) -> tuple[RosterRow, ...]:
    return tuple(_rows_by_identity(roster).values())


def _surface_family(variant: Surface) -> str:
    """Group the variants that describe the same task surface."""
    if variant in (Surface.BOOST_PAGE, Surface.EMPTY_BOOST):
        return 'boost'
    if variant in (Surface.ROWS_PRESENT, Surface.ROWS_ABSENT):
        return 'coin'
    return variant.value


def _observation_problem(state: ScreenState, variant: Surface | None) -> str | None:
    if variant is Surface.NON_APP:
        return 'a non-app clock/launcher surface is in the foreground'
    if state is ScreenState.LOADING:
        return 'the task surface is still loading'
    if state is ScreenState.POPUP:
        return 'a popup covers the task surface'
    if state is ScreenState.ERROR:
        return 'the task surface is in an error state'
    if variant is Surface.UNKNOWN:
        return 'the surface variant is UNKNOWN'
    if variant is Surface.REDEEM_INTERSTITIAL:
        return 'the reward interstitial covers the task surface'
    if variant is Surface.EMPTY_BOOST:
        return 'the empty boost page is a load fault, not an empty roster'
    return None


def _log_observation(
    logger: logging.Logger | None,
    observation: RosterObservation,
    *,
    note: str | None = None,
) -> None:
    if logger is None:
        return
    payload: dict[str, object] = {
        'event': 'roster_observation',
        'observation_seq': observation.sequence,
        'surface_variant': observation.surface_variant.value if observation.surface_variant is not None else None,
        'added': [row.label for row in observation.diff.added],
        'removed': [row.label for row in observation.diff.removed],
        'progress_moved': [change.as_dict() for change in observation.diff.progress_moved],
        'action_changed': [change.as_dict() for change in observation.diff.action_changed],
        'candidates': [row.label for row in observation.diff.candidates],
        'error': observation.error,
        'cap_reached': observation.cap_reached,
    }
    roster = observation.roster
    if roster is not None and (roster.incomplete or roster.split_failures):
        payload['roster_diagnostics'] = {
            'visible_action_count': roster.visible_action_count,
            'unassigned_action_count': roster.unassigned_action_count,
            'blocking_unassigned_action_count': roster.blocking_unassigned_action_count,
            'scroll_count': roster.scroll_count,
            'scroll_attempts': roster.scroll_attempts,
            'scroll_limit_reached': roster.scroll_limit_reached,
            'scroll_surface_lost': roster.scroll_surface_lost,
            'scroll_surface_unconfirmed': roster.scroll_surface_unconfirmed,
            'scroll_start_unconfirmed': roster.scroll_start_unconfirmed,
            'unreadable_count': roster.unreadable_count,
            'incomplete': roster.incomplete,
            'warning': roster.warning,
            'split_failures': [failure.as_dict() for failure in roster.split_failures],
        }
    if note is not None:
        payload['note'] = note
    level = logging.WARNING if roster is not None and (roster.incomplete or roster.split_failures) else logging.INFO
    logger.log(level, '%s', json.dumps(payload, separators=(',', ':'), sort_keys=True))


def _cap_from_environment(environment: Mapping[str, str]) -> int:
    name = _MAX_OBSERVATIONS_ENV
    raw = environment.get(name, '').strip()
    final_capture = False
    if not raw:
        name = _MAX_TASKS_ENV
        raw = environment.get(name, '').strip()
        final_capture = True
    if not raw:
        return DEFAULT_OBSERVATION_CAP
    try:
        cap = int(raw)
    except ValueError as exc:
        raise ValueError(f'{name} must be an integer, got {raw!r}') from exc
    if cap < 1:
        raise ValueError(f'{name} must be positive, got {cap!r}')
    return cap + 1 if final_capture else cap


class _ObservationFailure(Exception):
    """Internal marker: the frame is not a readable task surface."""


@dataclass(frozen=True, slots=True)
class BoostList:
    """The surface ``open_boost_list`` arrived at, and how it got there."""

    snapshot: Snapshot
    route: DiscoveryRoute
    detail: str
    classification: Classification | None = None
    tap: TapRecord | None = None
    retap: TapRecord | None = None
    retap_difference: float | None = None
    dismiss: DismissReport | None = None
    elapsed: float = 0.0
    history: tuple[ScreenState, ...] = ()

    @property
    def tap_attempts(self) -> int:
        """How many ``Earn more`` taps were issued (one, or one plus the re-tap)."""
        if self.retap is not None:
            return 2
        return 1 if self.tap is not None else 0

    @property
    def opened(self) -> bool:
        """Whether the route is the full boost page."""
        return self.route is DiscoveryRoute.BOOST

    @property
    def inline(self) -> bool:
        """Whether discovery degraded to the coin page's inline rows."""
        return self.route is DiscoveryRoute.INLINE

    @property
    def empty(self) -> bool:
        """Whether the boost page is the honest-looking empty state."""
        return is_empty_boost(self.snapshot)

    @property
    def status(self) -> RosterStatus:
        """The open result's status, using the same wording as a roster."""
        return RosterStatus.NOTHING_AVAILABLE if self.empty else RosterStatus.AVAILABLE

    def as_dict(self) -> dict[str, object]:
        """Render the route decision for the run report."""
        record: dict[str, object] = {
            'route': self.route.value,
            'detail': self.detail,
            'state': self.classification.state.value if self.classification is not None else None,
            'empty': self.empty,
            'elapsed': self.elapsed,
            'tap_attempts': self.tap_attempts,
            'history': [state.value for state in self.history],
        }
        if self.tap is not None:
            record['tap'] = self.tap.as_dict()
        if self.retap is not None:
            record['retap'] = self.retap.as_dict()
            record['retap_difference'] = self.retap_difference
        if self.dismiss is not None:
            record['dismiss'] = self.dismiss.as_dict()
        return record


# Backwards-readable aliases for callers that name the result by its purpose.
BoostOpenResult = BoostList
DiscoveryResult = BoostList


@dataclass(frozen=True, slots=True)
class CoinPageWait:
    """The frame the pre-tap coin-page wait settled on, and how it got there.

    ``settled`` is true only when the last frame is neither ``LOADING``,
    ``POPUP``, ``UNKNOWN`` nor a ``NON_APP`` surface. A dry run cannot dismiss a popup — that is an
    in-app tap — so it calls :func:`wait_for_coin_page` without
    ``dismiss_popup`` and receives the ``POPUP`` frame immediately instead of
    waiting out the deadline for a screen it is not allowed to touch.
    """

    snapshot: Snapshot
    classification: Classification
    history: tuple[ScreenState, ...]
    timed_out: bool

    @property
    def settled(self) -> bool:
        """Whether the page stopped loading without a modal, unknown or non-app frame."""
        return (
            not self.timed_out
            and self.classification.state
            not in (
                ScreenState.LOADING,
                ScreenState.POPUP,
                ScreenState.UNKNOWN,
            )
            and classify_surface(self.snapshot) is not Surface.NON_APP
        )

    def as_dict(self) -> dict[str, object]:
        """Render the wait for a run report."""
        return {
            'state': self.classification.state.value,
            'settled': self.settled,
            'timed_out': self.timed_out,
            'history': [state.value for state in self.history],
        }


def wait_for_coin_page(
    capture: CaptureSource,
    *,
    started: float | None = None,
    timeout: float = DEFAULT_BOOST_TIMEOUT,
    interval: float = DEFAULT_BOOST_INTERVAL,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    dismiss_popup: Callable[[Snapshot], None] | None = None,
) -> CoinPageWait:
    """Poll until the coin page is no longer the loading skeleton.

    This is the pre-tap wait :func:`open_boost_list` has always used: a loading
    hybrid page is not proof that ``Earn more`` is absent, so the frame is
    re-captured until it is no longer ``LOADING``. The measured failure in #76
    was the dry-run planner classifying the skeleton once and reporting a clean
    zero-step plan; the same helper now supplies both paths' settled frame.

    ``started`` lets a caller that already read the clock share its deadline
    without an extra read. ``dismiss_popup`` is the live path's in-app
    dismissal. It is ``None`` for a dry run, which returns on the first
    ``POPUP`` rather than pretending the page settled or spending a tap it must
    not issue. A deadline returns ``timed_out`` with the last frame and every
    state on the way, so a caller can name "still loading" or "not the coin
    page" instead of treating it as an empty page.

    ``UNKNOWN`` is deliberately not settled: the measured device sequence starts
    with the pre-transition frame, and returning on it was the #76 bug. The wait
    keeps polling until a coin-page or boost marker appears, the deadline ends,
    or a caller's capture guard names the repeating screen. A recognised
    ``NON_APP`` clock/launcher frame returns immediately as unsettled so its caller
    can fire the shortcut route instead of spending the deadline waiting for an
    app page that is not in the foreground (#116).
    """
    if timeout <= 0:
        raise ValueError('timeout must be positive')
    if interval <= 0:
        raise ValueError('interval must be positive')

    begin = clock() if started is None else started
    deadline = begin + timeout
    frame = _capture(capture)
    classification = classify(frame)
    history = [classification.state]
    if classify_surface(frame) is Surface.NON_APP:
        return CoinPageWait(
            snapshot=frame,
            classification=classification,
            history=tuple(history),
            timed_out=False,
        )

    while classification.state in (ScreenState.LOADING, ScreenState.POPUP, ScreenState.UNKNOWN):
        now = clock()
        if now >= deadline:
            return CoinPageWait(
                snapshot=frame,
                classification=classification,
                history=tuple(history),
                timed_out=True,
            )
        if classification.state is ScreenState.POPUP:
            if dismiss_popup is None:
                return CoinPageWait(
                    snapshot=frame,
                    classification=classification,
                    history=tuple(history),
                    timed_out=False,
                )
            dismiss_popup(frame)
        else:
            sleep(min(interval, max(0.0, deadline - now)))
        frame = _capture(capture)
        classification = classify(frame)
        history.append(classification.state)
        if classify_surface(frame) is Surface.NON_APP:
            return CoinPageWait(
                snapshot=frame,
                classification=classification,
                history=tuple(history),
                timed_out=False,
            )

    return CoinPageWait(
        snapshot=frame,
        classification=classification,
        history=tuple(history),
        timed_out=False,
    )


def open_boost_list(
    controller: Controller,
    capture: CaptureSource,
    corpus: PopupCorpus,
    *,
    templates: TemplateStore | None = None,
    timeout: float = DEFAULT_BOOST_TIMEOUT,
    interval: float = DEFAULT_BOOST_INTERVAL,
    settle: float = 0.0,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    logger: logging.Logger | None = None,
    on_dismiss: Callable[[DismissReport], None] | None = None,
) -> BoostList:
    """Open ``Earn more`` and wait for the boost destination.

    The destination header is either ``Coins boost`` (before 2026-11-29) or
    ``Earn more coins`` (from 2026-11-29); both are accepted so a staged rollout
    keeps working (#183). The initial frame is the coin page. If ``Earn more``
    is not there after the page has stopped loading and any popup has been
    swept, the same frame is returned with :attr:`DiscoveryRoute.INLINE`; no tap
    is issued and no exception is raised. Otherwise the label is tapped through
    :class:`Controller`, any popup seen on the way is closed with
    :func:`~aliexpress_coins.control.popups.dismiss_after`, and capture is
    polled until the boost marker and the same non-empty task set are visible
    on two consecutive frames (or the empty sentence is visible).

    The destination being visible always ends the wait, including on the frame
    that crosses the deadline. The two-frame settle is a courtesy for a list
    still rendering while budget remains; it is not a reason to report a page
    that is plainly on screen as never observed (#84).

    A tap can be swallowed on a cold transition. When the post-tap frames stay
    identical to the pre-tap coin page for a bounded interval and no boost
    marker or popup appears, the tap is retried once (two attempts total). The
    unchanged frame is the evidence that the first tap had no effect; a frame
    that is still changing, or a swept popup, is never re-tapped. The attempt
    count and the measured frame difference are logged. ``timeout`` bounds the
    pre-tap page wait and, separately, the navigation after the tap, so the
    error's "after tapping" duration is the time the tap has had.

    A frame that already contains the boost destination is *not* swept as a
    popup, and the sweep after a real popup runs with the ``coins_boost_sheet``
    family removed. That family's anchor is the destination's own
    ``Coins boost`` header, so sweeping it would close the list it was meant to
    open (including immediately after a different popup is dismissed). A
    genuine popup still classifies as ``POPUP`` and is swept normally, even
    when the header and some rows are still OCR-visible behind it. A
    destination-shaped ``POPUP`` frame with no other family is treated as the
    list rather than as an unclosable modal.
    """
    if timeout <= 0:
        raise ValueError('timeout must be positive')
    if interval <= 0:
        raise ValueError('interval must be positive')
    if settle < 0:
        raise ValueError('settle must not be negative')

    started = clock()
    dismiss: DismissReport | None = None

    def _dismiss_initial_popup(_snapshot: Snapshot) -> None:
        nonlocal dismiss
        dismiss = dismiss_after(
            controller,
            capture,
            corpus,
            templates=templates,
            settle=settle,
            clock=clock,
            sleep=sleep,
            logger=logger,
        )
        if on_dismiss is not None:
            on_dismiss(dismiss)

    # A loading coin page is not proof that the label is absent, and tapping
    # through a popup would land on the scrim even when OCR can still see the
    # label underneath it. Resolve those states first with the one wait the dry
    # run also uses; a settled page with no label is a real page variant and
    # degrades immediately.
    arrival = wait_for_coin_page(
        capture,
        started=started,
        timeout=timeout,
        interval=interval,
        clock=clock,
        sleep=sleep,
        dismiss_popup=_dismiss_initial_popup,
    )
    initial = arrival.snapshot
    initial_classification = arrival.classification

    if initial_classification.state is ScreenState.POPUP:
        raise StateTimeout(
            f'an initial popup still covers the coin page after {timeout:g}s; '
            f'no tap was issued for {EARN_MORE_LABEL!r}',
        )

    if _boost_arrived(initial):
        # The sheet is already open (a previous read, or the app restored it).
        # It is the boost route even though ``Earn more`` is behind it; looking
        # for the coin-page label first made this an "inline" read and let the
        # next scroll run from wherever the previous read stopped (#137).
        return BoostList(
            snapshot=initial,
            route=DiscoveryRoute.BOOST,
            detail=_arrival_detail(initial),
            classification=initial_classification,
            dismiss=dismiss,
        )

    earn_more = find_text(initial, EARN_MORE_LABEL)
    if earn_more is None:
        if is_inline_summary(initial):
            detail = (
                f'{EARN_MORE_LABEL!r} is absent from the four-row Daily coins summary; '
                'that page is an entry point, not a dispatch source'
            )
        else:
            detail = f'{EARN_MORE_LABEL!r} is absent; using the inline task rows on the coin page'
        return BoostList(
            snapshot=initial,
            route=DiscoveryRoute.INLINE,
            detail=detail,
            classification=initial_classification,
            dismiss=dismiss,
        )

    sweep_corpus = _without_destination_family(corpus)
    tap = controller.tap_box(
        earn_more.box,
        why='open the boost task list',
        label=EARN_MORE_LABEL,
    )
    # The navigation budget starts when the navigation does. Sharing the
    # pre-tap coin-page wait's clock made an 8 s "after tapping" message cover
    # time the tap had not been sent for; the failure in #84 spent most of the
    # budget before the tap.
    tap_started = clock()
    deadline = tap_started + timeout
    tap_signature = frame_signature(initial)
    retap: TapRecord | None = None
    retap_difference: float | None = None
    unchanged_polls = 0
    popup_seen = False

    observations: list[Observation] = []
    previous_signature: tuple[tuple[str, str, tuple[int, int] | None], ...] | None = None
    pending: Snapshot | None = None

    while True:
        snapshot = pending if pending is not None else _capture(capture)
        pending = None
        classification = classify(snapshot)
        now = clock()
        observations.append(
            Observation(elapsed=max(0.0, now - started), classification=classification),
        )

        # A modal over an already-rendered list still hides the rows beneath it.
        # Sweep it first; the destination family is already excluded so a real
        # popup cannot be mistaken for the list itself. A destination-shaped
        # POPUP frame with no other family is the list, not an unclosable modal.
        if classification.state is ScreenState.POPUP and not (
            _boost_arrived(snapshot) and _matching_family(snapshot, sweep_corpus) is None
        ):
            if now >= deadline:
                seen = ' -> '.join(item.classification.state.value for item in observations)
                raise StateTimeout(
                    f'{BOOST_HEADER_NAMES} was not observed within {timeout:g}s after tapping '
                    f'{EARN_MORE_LABEL!r} (taps={2 if retap is not None else 1}, last={classification.describe()}; '
                    f'history={seen})',
                )
            dismiss = dismiss_after(
                controller,
                capture,
                sweep_corpus,
                templates=templates,
                settle=settle,
                clock=clock,
                sleep=sleep,
                logger=logger,
            )
            if on_dismiss is not None:
                on_dismiss(dismiss)
            # A popup proves the first tap did something; do not re-tap after
            # sweeping it. The page the modal covered is the one to judge.
            popup_seen = True
            previous_signature = None
            unchanged_polls = 0
            continue

        if _boost_arrived(snapshot):
            # The destination is on screen, so the wait has ended even if the
            # clock crossed the deadline on this frame. Rejecting it here was
            # the #84 false timeout: the report named the boost page as "last"
            # while claiming it "was not observed within 8s". The signature
            # check only settles a still-changing list while there is budget
            # left for another frame.
            signature = () if is_empty_boost(snapshot) else _task_signature(snapshot)
            if not signature or signature == previous_signature or now >= deadline:
                return BoostList(
                    snapshot=snapshot,
                    route=DiscoveryRoute.BOOST,
                    detail=_arrival_detail(snapshot),
                    classification=classification,
                    tap=tap,
                    retap=retap,
                    retap_difference=retap_difference,
                    dismiss=dismiss,
                    elapsed=max(0.0, now - started),
                    history=tuple(item.classification.state for item in observations),
                )
            previous_signature = signature

        # A re-tap is allowed only when the frame proves the first tap had no
        # effect: the same coin page, still and identical to the pre-tap frame,
        # with the destination absent and no popup swept in between. A frame
        # that is still changing (the sheet opening) is never re-tapped, and a
        # non-PAGE frame resets the consecutive-polls evidence.
        if (
            retap is None
            and not popup_seen
            and not _boost_arrived(snapshot)
            and classification.state is ScreenState.PAGE
            and now < deadline
        ):
            difference = signature_difference(tap_signature, frame_signature(snapshot))
            unchanged_polls = unchanged_polls + 1 if difference <= STABLE_MAX_DIFFERENCE else 0
            if unchanged_polls >= BOOST_RETAP_STABLE_POLLS:
                # The judged frame is already OCR-age old. Re-capture immediately
                # before the tap: if the first tap opened the sheet during that
                # window, the fresh frame either shows the destination (returned
                # next iteration) or a changed coin page (no re-tap). This keeps
                # the tap from landing on a task row that moved under the old
                # coordinate.
                retry_frame = _capture(capture)
                retry_target = find_text(retry_frame, EARN_MORE_LABEL)
                fresh_difference = signature_difference(tap_signature, frame_signature(retry_frame))
                if (
                    retry_target is not None
                    and not _boost_arrived(retry_frame)
                    and fresh_difference <= STABLE_MAX_DIFFERENCE
                ):
                    retap = controller.tap_box(
                        retry_target.box,
                        why='retry opening the boost task list; the first tap left the coin page unchanged',
                        label=EARN_MORE_LABEL,
                    )
                    retap_difference = difference
                    unchanged_polls = 0
                    previous_signature = None
                    if logger is not None:
                        logger.warning(
                            '%s',
                            json.dumps(
                                {
                                    'event': 'boost_retap',
                                    'attempt': 2,
                                    'difference': round(difference, 4),
                                    'fresh_difference': round(fresh_difference, 4),
                                    'state': classification.state.value,
                                    'elapsed': round(max(0.0, now - tap_started), 3),
                                },
                                separators=(',', ':'),
                                sort_keys=True,
                            ),
                        )
                    continue
                # A missing label or a changed fresh frame is not retry
                # evidence: reset the consecutive count so the next loop waits
                # its interval instead of re-capturing back-to-back.
                unchanged_polls = 0
                pending = retry_frame
                continue
        else:
            unchanged_polls = 0

        if now >= deadline:
            seen = ' -> '.join(item.classification.state.value for item in observations)
            raise StateTimeout(
                f'{BOOST_HEADER_NAMES} was not observed within {timeout:g}s after tapping '
                f'{EARN_MORE_LABEL!r} (taps={2 if retap is not None else 1}, last={classification.describe()}; '
                f'history={seen})',
            )

        sleep(min(interval, max(0.0, deadline - now)))


def enumerate_roster(
    snapshot: Snapshot,
    catalogue: TaskCatalogue,
    *,
    route: DiscoveryRoute | None = None,
    action_labels: Sequence[str] = DEFAULT_ACTION_LABELS,
    settled_families: Collection[str] = (),
) -> Roster:
    """Read every task surface in ``snapshot`` in reading order.

    The streak card is a task surface with its own ``Collect`` control. Task
    rows below it are action-bearing rows whose title is the first meaningful
    label in the action's band; progress badges, rewards and the action itself
    are not part of the title or subtitle. A card whose task is already claimed
    has no action left, but it is still a row: when its title names a catalogue
    family and the card carries readable copy below that title, it is enumerated
    with ``action=None`` so it is counted as read and never dispatched (#150).
    The policy is *not* used to filter: denied and unrecognised rows remain in
    the roster with their reason, and a denied claimed row stays denied.
    ``settled_families`` are day-state identities that can no longer dispatch;
    a card failure naming one is dropped so a finished family cannot make the
    read look incomplete (#171).

    A known task title found in another row's copy is a split failure. The raw
    nearest-neighbour cluster is checked before the action-aware split, so a
    card or shortcut strip that chained onto a task row is reported even when
    the splitter already repaired it. When a title shares one OCR box with the
    container's copy, the action is left unassigned rather than handing another
    task's button to the container row.
    """
    rows = group_rows(snapshot.boxes, snapshot.geometry)
    visible_action_count = count_action_boxes(snapshot.boxes, snapshot.geometry, action_labels=action_labels)
    expanded: list[Row] = []
    split_failures = _cluster_split_failures(snapshot, action_labels)
    failure_index = {(failure.title, failure.container_title): index for index, failure in enumerate(split_failures)}
    orphan_actions: dict[int, tuple[str, str | None]] = {}
    for row in rows:
        action = find_action_in_row(row, action_labels)
        if action is None:
            expanded.append(row)
            continue
        parts, failure = _split_known_title_row(row, action, action_labels)
        expanded.extend(parts)
        if failure is not None:
            key = (failure.title, failure.container_title)
            existing = failure_index.get(key)
            if existing is None:
                failure_index[key] = len(split_failures)
                split_failures.append(failure)
            else:
                # An unrecovered reading outranks a recovered one: the
                # action-aware split is the stronger evidence when the raw
                # cluster thought a shared OCR box had been repaired.
                split_failures[existing] = min(
                    split_failures[existing],
                    failure,
                    key=lambda item: item.recovered,
                )
            if not failure.recovered:
                orphan_actions[id(action)] = key

    tolerance = row_tolerance(snapshot.boxes, snapshot.geometry)
    expanded = merge_orphan_known_titles(
        snapshot,
        expanded,
        action_labels,
        tolerance,
        subtitle_patterns=orphan_subtitle_patterns(catalogue),
    )
    cluster_of = _cluster_index(snapshot)
    cluster_rows = _rows_by_cluster(expanded, cluster_of)
    streak_entry, streak_rows = _streak_roster_entry(snapshot, expanded, catalogue, action_labels)
    entries: list[RosterEntry] = []
    seen: set[str] = set()
    assigned_actions: set[TextBox] = set()
    attributed: dict[tuple[str, str | None], str] = {}
    attributed_keys: dict[tuple[str, str | None], str] = {}
    unreadable = 0
    card_failure_titles: list[str] = []
    card_failure_keys: list[str | None] = []
    unreadable_cards: list[UnreadableCard] = []
    if streak_entry is not None and (streak_entry.action is not None or visible_action_count > 0):
        entries.append(streak_entry)
        seen.add(normalize(streak_entry.title))
        # The card's Collect/Claim is a streak control, not one of the GO
        # buttons the sanity count measures. Counting it as an assigned GO
        # would hide a task row that lost its action.
        if streak_entry.action is not None and _is_action_text(streak_entry.action.text, action_labels):
            assigned_actions.add(streak_entry.action)

    for index, row in enumerate(expanded):
        if index in streak_rows or _row_has_text(row, STREAK_MARKER):
            continue
        action = find_action_in_row(row, action_labels)
        if action is None:
            cluster = _cluster_identity(row, cluster_of)
            claimed = _claimed_roster_entry(
                snapshot,
                row,
                catalogue,
                action_labels,
                rows=cluster_rows.get(cluster, ()) if cluster is not None else (),
                tolerance=tolerance,
            )
            if claimed is None:
                # A catalogued title with no legible companion copy is a
                # partial render, not an empty day (#120/#137). A line below a
                # title is that card's subtitle, not a second unreadable title.
                found = _claimed_title_decision(snapshot, row, catalogue, action_labels)
                if (
                    found is not None
                    and not _is_mini_app_title(found[0])
                    and not _is_lower_line_of_previous_card(
                        snapshot,
                        row,
                        decision=found[2],
                        catalogue=catalogue,
                        action_labels=action_labels,
                        rows=cluster_rows.get(cluster, ()) if cluster is not None else (),
                        tolerance=tolerance,
                    )
                ):
                    card_failure_titles.append(found[0])
                    card_failure_keys.append(found[2].rule)
                    unreadable_cards.append(
                        UnreadableCard(
                            title=found[0],
                            key=found[2].rule,
                            allowed=found[2].allowed,
                            card_box=_card_rect(row.boxes, snapshot),
                            frame=snapshot,
                        ),
                    )
                elif found is None:
                    # A wrapped title whose continuation line is unreadable is
                    # still a partly read card, not an absent one (#189).
                    prefix = _prefix_known_title(row)
                    if prefix is not None:
                        prefix_decision = catalogue.decide(prefix)
                        card_failure_titles.append(prefix)
                        card_failure_keys.append(prefix_decision.rule)
                        unreadable_cards.append(
                            UnreadableCard(
                                title=prefix,
                                key=prefix_decision.rule,
                                allowed=prefix_decision.allowed,
                                card_box=_card_rect(row.boxes, snapshot),
                                frame=snapshot,
                            ),
                        )
                continue
            identity = normalize(claimed.title)
            if not identity or identity in seen:
                continue
            seen.add(identity)
            entries.append(claimed)
            continue
        candidates = _title_candidates(row, action, action_labels)
        card_lines, card_boxes, current_start = _card_lines(
            row,
            action,
            action_labels,
            rows=expanded,
            index=index,
            cluster_of=cluster_of,
            tolerance=tolerance,
        )
        resolved = _resolve_card_title(candidates, card_lines, current_start, catalogue, card_boxes)
        title = resolved.title
        subtitle = resolved.subtitle
        title_elements = tuple(box.text for box in resolved.title_boxes)
        if title is None:
            # An action-bearing row with no readable title is not a roster
            # row. Counting it keeps the read honest: it can never become an
            # "empty" roster that lets the night be called complete.
            unreadable += 1
            continue
        identity = normalize(title)
        if not identity or identity in seen:
            continue
        seen.add(identity)

        # The split failure is keyed by the action's identity, not by row
        # text: merge_orphan_known_titles may have rejoined the title line
        # after the failure was found, which is exactly how the 2026-11-29
        # Prize Land action was assigned to the row while its failure still
        # said "unassigned" (#185).
        orphan = orphan_actions.get(id(action))
        entry_action = None if orphan is not None else action
        policy_context = _policy_context(
            snapshot,
            row,
            candidates,
            action=action,
            title_elements=title_elements,
            subtitle_elements=tuple(box.text for box in resolved.subtitle_boxes),
        )
        decision = catalogue.decide(title, subtitle=subtitle, context=policy_context)
        inferred = decision.inferred
        if entry_action is not None and decision.denied and decision.rule is None:
            owned_title = ' '.join(policy_context.title_elements)
            owned_subtitle = ' '.join(policy_context.subtitle_elements)
            owns_card = normalize(owned_title) == normalize(title) and (
                subtitle is None or normalize(owned_subtitle) == normalize(subtitle)
            )
            inferred_decision = (
                infer_timed_decision(
                    title,
                    subtitle,
                    card_text=_join_boxes(card_lines),
                    action=entry_action.text,
                )
                if owns_card
                else None
            )
            if inferred_decision is not None:
                decision = inferred_decision
                inferred = True
        entries.append(
            RosterEntry(
                title=title,
                subtitle=subtitle,
                action=entry_action,
                progress=find_progress_badge(row),
                decision=decision,
                row=row,
                policy_context=policy_context,
                card_box=_card_rect(card_boxes, snapshot),
                label_fragments=tuple(box.text for box in resolved.title_boxes),
                reconstructed=resolved.reconstructed,
                inferred=inferred,
                frame=snapshot,
            ),
        )
        if orphan is None:
            assigned_actions.add(action)
        else:
            if decision.spec is not None:
                # The family is the stable identity a later sample may rename.
                attributed_keys[orphan] = decision.spec.key
            if orphan[1] is not None and normalize(title) != normalize(orphan[1]):
                # The shared action landed on a row whose title differs from the
                # copy the failure was found in. Keep that evidence visible even
                # though the action is withheld.
                attributed[orphan] = title

    if attributed or attributed_keys:
        enriched: list[RosterSplitFailure] = []
        for failure in split_failures:
            failure_identity = (failure.title, failure.container_title)
            owner = attributed.get(failure_identity)
            detail = failure.detail
            if owner is not None:
                detail = f'{failure.detail}; the shared action was found on {owner!r} and withheld from dispatch'
            enriched.append(
                replace(
                    failure,
                    attributed_to=owner,
                    attributed_key=attributed_keys.get(failure_identity),
                    detail=detail,
                ),
            )
        split_failures = enriched

    recorded_failures = _record_split_owner_dispositions(catalogue, split_failures)

    return Roster(
        entries=tuple(entries),
        route=route,
        catalogue_version=catalogue.version,
        default_deny_reason=catalogue.default_deny_reason,
        visible_action_count=visible_action_count,
        unassigned_action_count=max(len(orphan_actions), visible_action_count - len(assigned_actions)),
        unbound_actions=_unbound_actions_in_frame(
            snapshot,
            expanded,
            action_labels,
            assigned_actions,
            catalogue,
            excluded_ids=orphan_actions,
        ),
        split_failures=recorded_failures,
        unreadable_count=unreadable,
        unreadable_cards=tuple(unreadable_cards),
        card_structure_failures=len(card_failure_titles),
        card_structure_titles=tuple(card_failure_titles),
        card_structure_keys=tuple(card_failure_keys),
        settled_families=tuple(settled_families),
        inline_summary=is_inline_summary(snapshot),
    )


def collect_roster(
    controller: Controller,
    capture: CaptureSource,
    catalogue: TaskCatalogue,
    initial: Snapshot,
    *,
    route: DiscoveryRoute | None = None,
    action_labels: Sequence[str] = DEFAULT_ACTION_LABELS,
    settled_families: Collection[str] = (),
    max_scrolls: int = MAX_ROSTER_SCROLLS,
    settle: float = 0.0,
    sleep: Callable[[float], None] = time.sleep,
    start_at_top: bool = False,
) -> Roster:
    """Read the whole boost list, scrolling past the first screenful.

    The list is a single scrollable surface, so the first frame is only a
    screenful. Each swipe is viewport-relative and bounded by ``max_scrolls``;
    the search stops when the frame stops changing or when a frame names no
    title that was not already collected. Rows are merged by title, keeping the
    first readable copy, and the list is returned to the top so the caller's
    next action sees the same first screenful it would without scrolling.

    ``start_at_top`` makes the read prove its starting point. An already-open
    sheet can be wherever an earlier read or a row search left it; reading from
    that position returns only the rows below it and silently omits every row
    above (#137, #221). Upward swipes return it to the top before the downward
    scan, and the same bound applies. Every production caller passes ``True``;
    a read that cannot prove its top is reported as ``scroll_start_unconfirmed``
    and is never a complete enumeration.

    The action counters are aggregated across every read frame. A ``GO`` that
    never became a row in any frame therefore stays an unassigned action, which
    is what turns #107's per-frame count check into a whole-list check instead
    of a check on one screenful.

    Only the boost page scrolls. The coin page's inline rows are a different
    surface with its own layout; sweeping them would be an unmeasured gesture.
    A boost header with no readable row is not proof that the list is open: it
    is marked unconfirmed and returned without a swipe.

    Absence is evidence only from a read that can be proved complete. Hitting
    the scroll bound, leaving the boost surface, leaving a row without a title,
    or leaving a ``GO`` unassigned all make the roster incomplete; callers must
    treat those as unknown, never as done.
    """
    if max_scrolls < 1:
        raise ValueError(f'max_scrolls must be positive, got {max_scrolls!r}')
    if settle < 0:
        raise ValueError(f'settle must not be negative, got {settle!r}')
    first = enumerate_roster(
        initial,
        catalogue,
        route=route,
        action_labels=action_labels,
        settled_families=settled_families,
    )
    if not is_boost_page(initial) or is_empty_boost(initial):
        return first
    if not has_task_rows(initial):
        # The header alone is not the opened list. Do not spend a swipe on a
        # sheet whose rows have not rendered; the caller can route-retry.
        return replace(first, scroll_surface_unconfirmed=True)

    attempts = 0
    limit_reached = False
    surface_lost = False
    surface_unconfirmed = False

    frame = initial
    if start_at_top:
        frame, _, top_confirmed = _roster_to_top(
            controller,
            capture,
            frame,
            max_swipes=max_scrolls + 1,
            settle=settle,
            sleep=sleep,
        )
        if _left_boost_surface(frame):
            # The restore itself left the list. Do not spend a downward swipe
            # on a page whose rows are no longer the boost roster.
            return replace(first, scroll_surface_lost=True)
        if not top_confirmed:
            # A mid-list frame is not the start of the roster. Reading downward
            # from here silently omits every row above it, so the union is not
            # a full enumeration and the rows above stay unread (#221).
            return replace(first, scroll_start_unconfirmed=True)
        first = enumerate_roster(
            frame,
            catalogue,
            route=route,
            action_labels=action_labels,
            settled_families=settled_families,
        )

    rosters = [first]
    scrolls: list[SwipeRecord] = []
    revealing_scrolls = 0

    for _ in range(max_scrolls):
        attempts += 1
        scrolls.append(_roster_swipe(controller, frame, down=True))
        current, difference = _capture_after_gesture(capture, frame, settle=settle, sleep=sleep)
        # A scroll that leaves the boost surface is an unknown read: stop
        # issuing gestures instead of swiping through the launcher or a popup.
        if classify(current).state is ScreenState.POPUP or classify_surface(current) is not Surface.BOOST_PAGE:
            surface_lost = True
            break
        if difference <= STABLE_FRAME_MAX_DIFFERENCE:
            break
        revealing_scrolls += 1
        frame_roster = enumerate_roster(
            current,
            catalogue,
            route=route,
            action_labels=action_labels,
            settled_families=settled_families,
        )
        rosters.append(frame_roster)
        known = {normalize(entry.title) for roster in rosters[:-1] for entry in roster.entries}
        new_titles = {normalize(entry.title) for entry in frame_roster.entries if normalize(entry.title) not in known}
        frame = current
        if not new_titles:
            break
    else:
        limit_reached = True

    if revealing_scrolls and not surface_lost:
        # Return to the top with the same viewport-relative gesture. One extra
        # swipe is allowed to prove the top is stable; the bound is the number
        # of revealing swipes plus that proof.
        #
        # The restore frames are sampled too. On the restyled 2026-12-04 layout
        # a card title sits below the fold while its GO is visible at the next
        # scroll position; the downward swipe can skip over the frame that
        # carries both. The same card is then bound across frames by title and
        # geometry rather than being left as a title without a control (#226).
        frame = current
        for _ in range(revealing_scrolls + 1):
            scrolls.append(_roster_swipe(controller, frame, down=False))
            after, difference = _capture_after_gesture(capture, frame, settle=settle, sleep=sleep)
            # The restore gesture is still a gesture: a popup or a foreign
            # surface means the read stopped being about the boost list.
            if classify(after).state is ScreenState.POPUP or classify_surface(after) is not Surface.BOOST_PAGE:
                surface_lost = True
                break
            if difference <= STABLE_FRAME_MAX_DIFFERENCE:
                break
            rosters.append(
                enumerate_roster(
                    after,
                    catalogue,
                    route=route,
                    action_labels=action_labels,
                    settled_families=settled_families,
                ),
            )
            frame = after
        else:
            # The restore bound ran out without a stable top frame.
            surface_unconfirmed = True

    merged = _merge_frame_rosters(rosters)
    action_titles = {
        normalize(entry.title) for roster in rosters for entry in roster.entries if entry.action is not None
    }
    max_unassigned = max((roster.unassigned_action_count for roster in rosters), default=0)
    visible_action_count = len(action_titles) + max_unassigned
    assigned_titles = {normalize(entry.title) for entry in merged.entries if entry.action is not None}
    return replace(
        merged,
        visible_action_count=visible_action_count,
        unassigned_action_count=max(0, visible_action_count - len(assigned_titles)),
        scroll_count=revealing_scrolls,
        scroll_attempts=attempts,
        scroll_limit_reached=limit_reached,
        scroll_surface_lost=surface_lost,
        scroll_surface_unconfirmed=surface_unconfirmed,
        unreadable_count=max((roster.unreadable_count for roster in rosters), default=0),
    )


def _split_failure_identity(failure: RosterSplitFailure) -> tuple[str, str | None]:
    """The stable conflict identity across OCR casing and whitespace variants."""
    container = normalize(failure.container_title) if failure.container_title is not None else None
    return (normalize(failure.title), container)


def _merge_split_failures(failures: Iterable[RosterSplitFailure]) -> tuple[RosterSplitFailure, ...]:
    """Union split failures by the conflict they describe, preferring a failed split.

    OCR row text and casing vary between samples of the same card, so neither is
    an identity. An unrecovered reading outranks a recovered one for the same
    title pair: the raw cluster may have thought a shared OCR box was repaired
    while the action-aware split still could not assign the control (#185).
    """
    merged: dict[tuple[str, str | None], RosterSplitFailure] = {}
    for failure in failures:
        key = _split_failure_identity(failure)
        existing = merged.get(key)
        if existing is None:
            merged[key] = failure
        else:
            merged[key] = min(
                existing,
                failure,
                key=lambda item: (item.recovered, item.attributed_to is None, item.attributed_key is None),
            )
    return tuple(merged.values())


def merge_rosters(accumulated: Roster | None, current: Roster) -> Roster:
    """Merge two reads of the rotating sheet by identity, keeping the union.

    The server rotates rows in place, so the latest frame is a *sample*, not the
    whole night's work. Identity is the catalogue key when the row is allowed and
    the normalised title otherwise, which keeps an OCR case/spacing change from
    creating a second row. A later read wins for a row it repeats, because its
    badge and action are the fresher evidence; rows only the earlier read saw
    stay in the union so they remain candidates. Daily state, the blacklist and
    the settled/blocked sets still decide whether a retained row may dispatch,
    and the caller supplies the latest surface metadata.

    ``current`` owns the surface diagnostics: the final read is what proves the
    sheet could be read completely. The union only widens the row set. Card
    failures are the exception: a failure from any sample survives only when no
    sample read that title as a row, because one complete read refutes a partial
    render while a title that was never a row is still unknown.

    Split failures also survive from any sample. A later clean read of the same
    row does not prove the shared action belongs to that row, so dropping the
    failure would make the orphan dispatchable again (#185).
    """
    if accumulated is None:
        return current
    if (
        not accumulated.entries
        and not accumulated.card_structure_failures
        and not accumulated.card_structure_titles
        and not accumulated.split_failures
    ):
        return current
    entries: dict[str, RosterEntry] = {}
    order: list[str] = []
    for entry in accumulated.entries:
        identity = _entry_identity(entry)
        if identity not in entries:
            order.append(identity)
        entries[identity] = entry
    for entry in current.entries:
        identity = _entry_identity(entry)
        if identity not in entries:
            order.append(identity)
            entries[identity] = entry
        else:
            entries[identity] = _merge_entries(entries[identity], entry)
    card_failures, card_titles, card_keys = _merged_card_structure((accumulated, current))
    settled = tuple(dict.fromkeys((*accumulated.settled_families, *current.settled_families)))
    confirmed = tuple(dict.fromkeys((*accumulated.confirmed_claims, *current.confirmed_claims)))
    withdrawn = tuple(dict.fromkeys((*accumulated.withdrawn_families, *current.withdrawn_families)))
    split_failures = _merge_split_failures((*accumulated.split_failures, *current.split_failures))
    bound, unbound_actions = _bind_unbound_actions(
        _apply_card_titles(
            _bind_family_entries(tuple(entries[identity] for identity in order)),
            (*accumulated.unreadable_cards, *current.unreadable_cards),
        ),
        (*accumulated.unbound_actions, *current.unbound_actions),
    )
    return replace(
        current,
        entries=bound,
        visible_action_count=max(accumulated.visible_action_count, current.visible_action_count),
        unassigned_action_count=max(accumulated.unassigned_action_count, current.unassigned_action_count),
        unbound_actions=unbound_actions,
        unreadable_cards=tuple(dict.fromkeys((*accumulated.unreadable_cards, *current.unreadable_cards))),
        split_failures=split_failures,
        card_structure_failures=card_failures,
        card_structure_titles=card_titles,
        card_structure_keys=card_keys,
        settled_families=settled,
        confirmed_claims=confirmed,
        withdrawn_families=withdrawn,
    )


def _entry_identity(entry: RosterEntry) -> str:
    """The cross-read key: catalogue key when known, otherwise the title."""
    return entry.key if entry.key is not None else normalize(entry.title)


def _merge_entries(previous: RosterEntry, current: RosterEntry) -> RosterEntry:
    """Merge two reads of one family, with a live action outranking a claim.

    The sheet rotates and repaints, so a later frame is not automatically
    stronger evidence about a control. A family any settled sample offered with
    a dispatch target is still dispatchable; a later unpainted or claimed frame
    may not withdraw that offer (#195). With no live action in either sample, a
    positive claim marker survives, and two no-action card samples confirm a
    claim that a single mid-render frame could not.

    An incomplete ``N/M`` counter is contrary evidence, not a claim: a second
    actionless read of ``0/6`` still shows work left, so it stays unvalidated
    rather than being promoted to a false settlement.
    """
    previous_live = previous.dispatch_target is not None
    current_live = current.dispatch_target is not None
    if previous_live and not current_live:
        return replace(previous, claimed=False, claim_samples=0)
    if current_live:
        return replace(current, claimed=False, claim_samples=0)
    if previous.claimed or current.claimed:
        return replace(current, claimed=True, claim_samples=0)
    if _has_incomplete_progress(previous) or _has_incomplete_progress(current):
        contrary = previous if _has_incomplete_progress(previous) else current
        return replace(contrary, claimed=False, claim_samples=0)
    if previous.row is current.row:
        # The same read merged again (the pass loop folds the latest sample into
        # the union more than once). That is not a second settled sample, so it
        # must not promote an unconfirmed mid-render card to a claim (#195).
        return replace(current, claimed=False, claim_samples=max(previous.claim_samples, current.claim_samples))
    samples = previous.claim_samples + current.claim_samples
    if samples >= 2:
        return replace(current, claimed=True, claim_samples=0)
    return replace(current, claimed=False, claim_samples=samples)


def _has_incomplete_progress(entry: RosterEntry) -> bool:
    """Whether the card's own counter says work remains."""
    return entry.progress is not None and not entry.progress.complete


def _roster_to_top(
    controller: Controller,
    capture: CaptureSource,
    frame: Snapshot,
    *,
    max_swipes: int,
    settle: float,
    sleep: Callable[[float], None],
) -> tuple[Snapshot, list[SwipeRecord], bool]:
    """Swipe a boost list back to its top before the downward read.

    The first upward swipe is always issued: it is the only way to prove the
    list is already at the top (the frame comes back unchanged). A popup or a
    foreign surface ends the attempt and leaves the caller to report the lost
    surface rather than scrolling an unknown page.

    The boolean is true only when a stable frame proved the top was reached.
    Exhausting the swipe bound returns false so the caller can mark the roster
    unconfirmed instead of reading a possible mid-list frame as the top.
    """
    swipes: list[SwipeRecord] = []
    for _ in range(max_swipes):
        swipes.append(_roster_swipe(controller, frame, down=False))
        after, difference = _capture_after_gesture(capture, frame, settle=settle, sleep=sleep)
        frame = after
        if _left_boost_surface(after):
            return frame, swipes, False
        if difference <= STABLE_FRAME_MAX_DIFFERENCE:
            return frame, swipes, True
    return frame, swipes, False


def _capture_after_gesture(
    capture: CaptureSource,
    previous: Snapshot,
    *,
    settle: float,
    sleep: Callable[[float], None],
) -> tuple[Snapshot, float]:
    """Capture after a swipe without trusting a frame that raced the gesture.

    ``screencap`` can return the pre-swipe frame when it is taken while the
    list is still moving. Treating that stale frame as "the list did not move"
    left an already-open sheet at the bottom, which is how #137 collapsed a
    fresh-day roster to one row. When the first frame looks unchanged and a
    settle window is configured, poll it again before believing the end of the
    list; a genuinely unchanged frame is returned unchanged.
    """
    if settle > 0:
        sleep(settle)
    frame = _capture(capture)
    if _left_boost_surface(frame):
        return frame, 1.0
    difference = frame_difference(previous, frame)
    if settle <= 0 or difference > STABLE_FRAME_MAX_DIFFERENCE:
        return frame, difference
    for _ in range(2):
        sleep(settle)
        frame = _capture(capture)
        if _left_boost_surface(frame):
            return frame, 1.0
        difference = frame_difference(previous, frame)
        if difference > STABLE_FRAME_MAX_DIFFERENCE:
            break
    return frame, difference


def _left_boost_surface(frame: Snapshot) -> bool:
    """Whether a gesture frame is no longer the un-obscured boost list."""
    return classify(frame).state is ScreenState.POPUP or classify_surface(frame) is not Surface.BOOST_PAGE


def _roster_swipe(controller: Controller, frame: Snapshot, *, down: bool) -> SwipeRecord:
    """One viewport-relative swipe; no device pixel is stored."""
    if down:
        start_y = frame.height * SCROLL_START_FRACTION
        end_y = frame.height * (SCROLL_START_FRACTION - SCROLL_VIEWPORT_FRACTION)
    else:
        # Begin inside the list, below the sheet's fixed header. Starting at
        # the downward swipe's end point lands on the header and moves nothing.
        start_y = frame.height * ROSTER_RESTORE_START_FRACTION
        end_y = frame.height * ROSTER_RESTORE_END_FRACTION
    return controller.swipe_for_observation(
        (frame.width / 2.0, start_y),
        (frame.width / 2.0, end_y),
        why='read every row of the Coins boost list' if down else 'restore the Coins boost list to its top',
        label='roster scroll',
    )


def _merged_card_structure(rosters: Sequence[Roster]) -> tuple[int, tuple[str, ...], tuple[str | None, ...]]:
    """Union the card failures of several reads, keeping their untitled residual.

    Failures with a known catalogue key are the same failure even when the OCR
    label varies; without a key the normalised title is the identity, and a
    keyless failure is upgraded when another sample supplies that title's key.
    ``Roster`` reconciles the union against the merged entries, which is what
    drops a failure another sample read as a row. The untitled residual is the
    largest any sample carried, because an unnamed failure has no identity to
    deduplicate against.
    """
    failures: dict[tuple[str, str], tuple[str, str | None]] = {}
    for roster in rosters:
        keys = _aligned_card_keys(roster.card_structure_titles, roster.card_structure_keys)
        for title, key in zip(roster.card_structure_titles, keys, strict=True):
            identity = ('key', key) if key is not None else ('title', normalize(title))
            if identity in failures:
                continue
            same_title = next(
                (
                    existing
                    for existing, (known_title, _) in failures.items()
                    if normalize(known_title) == normalize(title)
                ),
                None,
            )
            if same_title is not None:
                if failures[same_title][1] is None and key is not None:
                    failures.pop(same_title)
                    failures[identity] = (title, key)
                continue
            failures[identity] = (title, key)
    items = tuple(failures.values())
    titles = tuple(title for title, _ in items)
    keys = tuple(key for _, key in items)
    untitled = max(
        (max(0, roster.card_structure_failures - len(roster.card_structure_titles)) for roster in rosters),
        default=0,
    )
    return len(titles) + untitled, titles, keys


def _bind_family_entries(entries: Sequence[RosterEntry]) -> tuple[RosterEntry, ...]:
    """Join two readings of one allowed family into the strongest row.

    The restyled sheet can show a row's title on one sampled frame and its
    control on another. The card reader then produces two catalogue-matching
    entries for the same family, or a title-only entry beside the action row.
    Identity is the catalogue key, not the OCR title: the action frame may only
    have the subtitle alias, while the title frame carries the rendered title.
    The first-seen title and copy are kept; the live action is attached to it.
    """
    merged: list[RosterEntry] = []
    position: dict[str, int] = {}
    for entry in entries:
        key = entry.key
        if not entry.allowed or key is None:
            merged.append(entry)
            continue
        index = position.get(key)
        if index is None:
            position[key] = len(merged)
            merged.append(entry)
            continue
        merged[index] = _combine_family_reads(merged[index], entry)
    return tuple(merged)


def _combine_family_reads(previous: RosterEntry, current: RosterEntry) -> RosterEntry:
    """Attach a live action from one frame to the title card read in another."""
    if previous.dispatch_target is None and not previous.claimed and current.dispatch_target is not None:
        return replace(
            previous,
            action=current.action,
            row=current.row,
            progress=previous.progress or current.progress,
            card_box=previous.card_box or current.card_box,
            frame=current.frame,
            claimed=False,
            claim_samples=0,
        )
    return _merge_entries(previous, current)


def _apply_card_titles(
    entries: Sequence[RosterEntry],
    cards: Sequence[UnreadableCard],
) -> tuple[RosterEntry, ...]:
    """Use a title-only card's rendered title on the frame that found its action.

    A frame can show the complete title with no control; a later frame can show
    the control and only the subtitle alias. The family key joins them, and the
    earlier frame's title is the rendered label an executor should search for.
    """
    titles = {
        card.key: card.title
        for card in cards
        if card.key is not None and card.title and any(entry.key == card.key for entry in entries)
    }
    if not titles:
        return tuple(entries)
    return tuple(
        replace(entry, title=titles[entry.key])
        if entry.key is not None
        and entry.key in titles
        and _whole_known_title(entry.title) is None
        and normalize(titles[entry.key]) != normalize(entry.title)
        else entry
        for entry in entries
    )


def _unbound_matches_entry(action: UnboundAction, entry: RosterEntry) -> bool:
    """Whether an unbound control provably belongs to ``entry``'s family."""
    if not entry.allowed or entry.claimed or entry.action is not None or entry.key is None:
        return False
    if action.key is not None and action.key == entry.key:
        return True
    folded = normalize(action.row)
    labels = [entry.title, *(entry.spec.label_patterns if entry.spec is not None else ())]
    return any(label and normalize(label) in folded for label in labels)


def _bind_unbound_actions(
    entries: Sequence[RosterEntry],
    actions: Sequence[UnboundAction],
) -> tuple[tuple[RosterEntry, ...], tuple[UnboundAction, ...]]:
    """Attach each provably owned action to its row; keep the rest unbound."""
    bound = list(entries)
    remaining: list[UnboundAction] = []
    for action in actions:
        index = next((position for position, entry in enumerate(bound) if _unbound_matches_entry(action, entry)), None)
        if index is None:
            remaining.append(action)
            continue
        entry = bound[index]
        bound[index] = replace(
            entry,
            action=action.action,
            card_box=entry.card_box or action.card_box,
            frame=action.frame or entry.frame,
            claimed=False,
            claim_samples=0,
        )
    return tuple(bound), tuple(remaining)


def _merge_frame_rosters(rosters: Sequence[Roster]) -> Roster:
    """Merge per-frame reads by title, in first-seen order."""
    if not rosters:
        raise ValueError('at least one frame roster is required')
    first = rosters[0]
    entries: dict[str, RosterEntry] = {}
    order: list[str] = []
    for roster in rosters:
        for entry in roster.entries:
            identity = normalize(entry.title)
            if identity not in entries:
                entries[identity] = entry
                order.append(identity)
            else:
                entries[identity] = _merge_entries(entries[identity], entry)
    failures = _merge_split_failures(failure for roster in rosters for failure in roster.split_failures)
    card_failures, card_titles, card_keys = _merged_card_structure(rosters)
    settled = tuple(dict.fromkeys(key for roster in rosters for key in roster.settled_families))
    confirmed = tuple(dict.fromkeys(key for roster in rosters for key in roster.confirmed_claims))
    withdrawn = tuple(dict.fromkeys(key for roster in rosters for key in roster.withdrawn_families))
    bound, unbound_actions = _bind_unbound_actions(
        _apply_card_titles(
            _bind_family_entries(tuple(entries[identity] for identity in order)),
            tuple(card for roster in rosters for card in roster.unreadable_cards),
        ),
        tuple(action for roster in rosters for action in roster.unbound_actions),
    )
    return Roster(
        entries=bound,
        route=first.route,
        catalogue_version=first.catalogue_version,
        default_deny_reason=first.default_deny_reason,
        visible_action_count=max((roster.visible_action_count for roster in rosters), default=0),
        unassigned_action_count=max((roster.unassigned_action_count for roster in rosters), default=0),
        unbound_actions=unbound_actions,
        unreadable_cards=tuple(card for roster in rosters for card in roster.unreadable_cards),
        split_failures=failures,
        card_structure_failures=card_failures,
        card_structure_titles=card_titles,
        card_structure_keys=card_keys,
        settled_families=settled,
        confirmed_claims=confirmed,
        withdrawn_families=withdrawn,
        inline_summary=any(roster.inline_summary for roster in rosters),
    )


def discover_roster(
    controller: Controller,
    capture: CaptureSource,
    corpus: PopupCorpus,
    catalogue: TaskCatalogue,
    *,
    navigate: RouteFirer | None = None,
    entry_route: SurfaceRoute = SurfaceRoute.SHORTCUT,
    after_first_navigation: Callable[[SurfaceRoute], None] | None = None,
    refresh: bool = True,
    scroll: bool = True,
    templates: TemplateStore | None = None,
    timeout: float = DEFAULT_BOOST_TIMEOUT,
    interval: float = DEFAULT_BOOST_INTERVAL,
    settle: float = 0.0,
    action_labels: Sequence[str] = DEFAULT_ACTION_LABELS,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    logger: logging.Logger | None = None,
    on_dismiss: Callable[[DismissReport], None] | None = None,
) -> Roster:
    """Open the best available surface, apply the route policy and enumerate it.

    This is the integration point for the run loop and #38. It returns a roster
    whose :attr:`Roster.route` records ``boost`` or ``inline`` and whose
    :attr:`Roster.surface_variant` / :attr:`Roster.routes_taken` record what the
    page looked like and which route produced it.

    ``navigate`` is the flow layer's route firer. When supplied, the policy is:

    1. fire the shortcut route once (the app must already be started and warm);
    2. call ``after_first_navigation`` immediately after that first fire, before
       the first read, so the additive widget visit can select the page variant
       the roster is about to read (#205). The hook runs only on the first fire,
       never on the refresh re-entry;
    3. if the surface has no usable rows, fire the shortcut **once more** and try
       again — the measured failure is a cold-start first-load race, and a warm
       re-entry populates the list;
    4. if rows are still absent, return an empty roster. Its status is
       ``nothing available``, not an error.

    The budget is exactly :data:`SURFACE_REFRESH_LIMIT`. More attempts do not
    help: the roster is server-driven, so repeated navigation cannot create
    tasks and only resembles automation. When ``navigate`` is ``None`` the
    caller has already arrived; the function classifies and enumerates that
    single frame and records no route.

    Rows present are never re-navigated. The first route either works and the
    run proceeds, or it does not and the one permitted refresh runs. A needless
    relaunch is a chance to lose a page that was already loaded.
    """
    routes: list[SurfaceRoute] = []
    variants: list[Surface] = []
    refresh_attempted = False

    def _open() -> tuple[Roster, Surface]:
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
            on_dismiss=on_dismiss,
        )
        variant = classify_surface(opened.snapshot)
        variants.append(variant)
        roster = (
            collect_roster(
                controller,
                capture,
                catalogue,
                opened.snapshot,
                route=opened.route,
                action_labels=action_labels,
                settle=settle,
                sleep=sleep,
                # A sheet can open at the app's remembered scroll position even
                # after a fresh ``Earn more`` tap. Reading downward from there
                # omits every row above the first frame, which is how a live
                # read saw the lower rows but neither top row (#221). Proving
                # the top is part of a full enumeration, not a bound.
                start_at_top=True,
            )
            if scroll
            else enumerate_roster(
                opened.snapshot,
                catalogue,
                route=opened.route,
                action_labels=action_labels,
            )
        )
        return roster, variant

    # The widget visit is additive (#205): the caller hooks it after this first
    # shortcut fire and before the read, so the selected layout is what the
    # roster sees. It is not a fallback route and must not run on the refresh.
    if navigate is not None:
        navigate(entry_route)
        routes.append(entry_route)
        if after_first_navigation is not None:
            after_first_navigation(entry_route)

    roster, variant = _open()

    if (
        refresh
        and navigate is not None
        and len(routes) < SURFACE_REFRESH_LIMIT + 1
        and roster.empty
        and variant is not Surface.REDEEM_INTERSTITIAL
    ):
        refresh_attempted = True
        navigate(entry_route)
        routes.append(entry_route)
        roster, variant = _open()

    return replace(
        roster,
        surface_variant=variant,
        routes_taken=tuple(routes),
        refresh_attempted=refresh_attempted,
        variants_seen=tuple(variants),
    )


def _boost_arrived(snapshot: Snapshot) -> bool:
    if not is_boost_page(snapshot):
        return False
    return is_empty_boost(snapshot) or has_task_rows(snapshot)


def _task_signature(snapshot: Snapshot) -> tuple[tuple[str, str, tuple[int, int] | None], ...]:
    """The title/action/progress set used to prove the list stopped changing.

    This is a content signature, not a frame description: sorting prevents a
    pure row reorder from looking like unfinished rendering or a changed page.
    """
    signature: list[tuple[str, str, tuple[int, int] | None]] = []
    for row in group_rows(snapshot.boxes, snapshot.geometry):
        action = find_action_in_row(row)
        if action is None:
            continue
        title, _ = _title_and_subtitle(row, action, DEFAULT_ACTION_LABELS)
        if title is None:
            continue
        badge = find_progress_badge(row)
        progress = (badge.completed, badge.total) if badge is not None else None
        signature.append((normalize(title), normalize(action.text), progress))
    return tuple(sorted(signature, key=lambda item: (item[0], item[1], item[2] or (-1, -1))))


def _arrival_detail(snapshot: Snapshot) -> str:
    if is_empty_boost(snapshot):
        return f'{BOOST_HEADER_NAMES} sheet is empty ({EMPTY_BOOST_MARKER!r}); report nothing available'
    return f'{EARN_MORE_LABEL!r} opened the boost task list ({BOOST_HEADER_NAMES})'


def _cluster_split_failures(
    snapshot: Snapshot,
    action_labels: Sequence[str],
) -> list[RosterSplitFailure]:
    """Report raw clusters that joined a known title to a neighbouring row.

    :func:`group_rows` splits an action-bearing cluster around the action's
    derived band, which repairs both measured directions: card copy above a
    task row (``Search for what you love``) and the mini-app strip below one
    (``Play & Earn``). By then the text is no longer in a subtitle, so the
    failure is invisible to :func:`_split_known_title_row`. Looking at the raw
    cluster keeps the evidence: two or more known titles chained together, with
    at least one of them outside the action's band.
    """
    clusters = group_row_clusters(snapshot.boxes, snapshot.geometry)
    if not clusters:
        return []
    tolerance = row_tolerance(snapshot.boxes, snapshot.geometry)
    failures: list[RosterSplitFailure] = []
    for cluster in clusters:
        action = find_action_in_row(Row(cluster), action_labels)
        if action is None:
            continue
        if count_action_boxes(cluster, snapshot.geometry, action_labels=action_labels) > 1:
            # Two task rows chained by proximity are already split between
            # their buttons. Each title is near its own action, so a warning
            # here would cry wolf on a clean read.
            continue
        titled = [(box, title) for box in cluster for title in (_whole_known_title(box.text),) if title is not None]
        if len(titled) < 2:
            continue
        titled.sort(key=lambda item: item[0].center[1])
        host_title = titled[0][1]
        if not any(abs(box.center[1] - action.center[1]) > tolerance for box, _ in titled):
            continue
        row_text = Row(cluster).text
        for _, title in titled[1:]:
            failures.append(
                RosterSplitFailure(
                    title=title,
                    container_title=host_title,
                    row=row_text,
                    recovered=True,
                    detail=f'{title!r} was grouped into {host_title!r}; the splitter separated it',
                ),
            )
    return failures


def _whole_known_title(text: str) -> str | None:
    """A known title that is its own OCR box, not a phrase inside a subtitle."""
    for title in _KNOWN_ROW_TITLES:
        if similarity(title, text) >= 0.9:
            return title
    return None


def _prefix_known_title(row: Row) -> str | None:
    """The known title whose beginning this card's first line reads.

    A card cut by the fold can show only ``Check in to win Shopping`` with its
    ``credits`` continuation below the screen (2026-11-30). The fragment is not
    a catalogue label, but it is a prefix of one, so the card is reported as
    unreadable under the full title instead of vanishing from the union. Only
    the first text-bearing box is considered: a lower line is the card's
    subtitle, not a second title.
    """
    for box in row.boxes:
        text = box.text.strip()
        if box.score < DEFAULT_MIN_OCR_SCORE or not any(character.isalpha() for character in text):
            continue
        folded = normalize(text)
        if len(folded.split()) < 2:
            return None
        for title in TASK_TITLES:
            full = normalize(title)
            if full != folded and full.startswith(folded):
                return title
        whole = _whole_known_title(text)
        if whole is not None and whole in TASK_TITLES:
            return whole
        return None
    return None


def orphan_subtitle_patterns(catalogue: TaskCatalogue) -> dict[str, tuple[str, ...]]:
    """Map each measured task title to its catalogue subtitle aliases."""
    hints: dict[str, tuple[str, ...]] = {}
    for title in TASK_TITLES:
        decision = catalogue.decide(title)
        patterns: tuple[str, ...] = ()
        if decision.spec is not None:
            patterns = (*decision.spec.label_patterns, *decision.spec.card_subtitles)
        elif decision.rule is not None:
            try:
                patterns = catalogue.denied_by_key(decision.rule).label_patterns
            except KeyError:  # pragma: no cover - decide() only returns catalogue keys
                patterns = ()
        hints[title] = tuple(pattern for pattern in patterns if normalize(pattern) != normalize(title))
    return hints


def merge_orphan_known_titles(
    snapshot: Snapshot,
    rows: Sequence[Row],
    action_labels: Sequence[str],
    tolerance: float,
    *,
    subtitle_patterns: Mapping[str, Sequence[str]] | None = None,
) -> list[Row]:
    """Rejoin a task title that the action band split from its own card.

    The 2026-11-29 sheet renders taller rows: the title-to-``GO`` centre gap is
    about 115 px while the frame-derived band is 112.5 px, so the title is left
    in its own action-less row and the button row names only the subtitle
    (issue #183). The 2026-11-30 card is taller still (title-to-``GO`` centre gap
    about 116 px against a 113.6 px band) and stacks the badge and the ``+1``
    marker around the subtitle, so ``GO`` also splits the subtitle's own lines
    (issue #189).

    A merge is allowed only when the two rows came from one raw OCR card and the
    lower row is provably that card's body: it carries a catalogue subtitle
    alias, or a text line wrapped below the control. Proximity alone is not
    evidence: a known title whose control failed to render must not borrow the
    next task row's button, or default-deny could be bypassed. A badge or
    ``+1`` alone is not card-body evidence: every row prints them, so the next
    card's markers would otherwise let a failed title borrow its button.
    """
    cluster_of = _cluster_index(snapshot)
    hints = subtitle_patterns or {}
    merged: list[Row] = []
    index = 0
    while index < len(rows):
        row = rows[index]
        title = _whole_known_title(row.text) or _prefix_known_title(row)
        following = rows[index + 1] if index + 1 < len(rows) else None
        following_action = find_action_in_row(following, action_labels) if following is not None else None
        same_card = (
            following is not None
            and _cluster_identity(row, cluster_of) is not None
            and _cluster_identity(row, cluster_of) == _cluster_identity(following, cluster_of)
        )
        has_subtitle = following is not None and any(
            normalize(pattern) in normalize(_card_copy_text(following, action_labels))
            for pattern in hints.get(title or '', ())
        )
        if (
            find_action_in_row(row, action_labels) is None
            and title is not None
            and title in TASK_TITLES
            and following is not None
            and following_action is not None
            and following.top - row.bottom <= tolerance
            and not any(_whole_known_title(box.text) is not None for box in following.boxes)
            and same_card
            and has_subtitle
        ):
            merged.append(Row((*row.boxes, *following.boxes)))
            index += 2
            continue
        merged.append(row)
        index += 1
    return merged


def _card_copy_text(row: Row, action_labels: Sequence[str]) -> str:
    """The card copy in a row, without the control, badge or reward marker.

    ``GO`` can sit between the two lines of a wrapped subtitle, so matching a
    subtitle alias against ``row.text`` would make the alias look absent. Only
    the box that carries the action is removed; every other text line is joined
    in reading order.
    """
    action = find_action_in_row(row, action_labels)
    return ' '.join(
        box.text.strip()
        for box in row.boxes
        if box is not action and not _is_reward_text(box.text) and parse_progress_badge(box.text) is None
    )


def _split_known_title_row(
    row: Row,
    action: TextBox,
    action_labels: Sequence[str],
) -> tuple[tuple[Row, ...], RosterSplitFailure | None]:
    """Undo a known task title swallowed by another row's subtitle."""
    title, _ = _title_and_subtitle(row, action, action_labels)
    if title is None:
        return (row,), None

    embedded = _known_title_in_text(title, exclude=title, embedded=True)
    if embedded is not None:
        return (row,), RosterSplitFailure(
            title=embedded,
            container_title=title,
            row=row.text,
            recovered=False,
            detail=f'{embedded!r} shares one OCR box with {title!r}; its action was left unassigned',
        )

    candidates = _title_candidates(row, action, action_labels)
    for box in candidates[1:]:
        consumed = _known_title_in_text(box.text)
        if consumed is None:
            # A recognised task title is never another row's subtitle. When it
            # shares this OCR box with the container's copy, the split failed
            # and the title cannot be recovered as its own row.
            embedded = _known_title_in_text(box.text, embedded=True)
            if embedded is not None and embedded in TASK_TITLES:
                return (row,), RosterSplitFailure(
                    title=embedded,
                    container_title=title,
                    row=row.text,
                    recovered=False,
                    detail=(
                        f'{embedded!r} shares one OCR box with the subtitle copy; '
                        "a recognised task title is never another row's subtitle"
                    ),
                )
            continue
        before = tuple(
            item
            for item in row.boxes
            if item is not action and parse_progress_badge(item.text) is None and item.center[1] < box.center[1]
        )
        after = tuple(
            item
            for item in row.boxes
            if item is action
            or item is box
            or parse_progress_badge(item.text) is not None
            or item.center[1] >= box.center[1]
        )
        if not before:
            continue
        return (Row(before), Row(after)), RosterSplitFailure(
            title=consumed,
            container_title=title,
            row=row.text,
            recovered=True,
            detail=f'{consumed!r} was grouped into {title!r}; split at its own title box',
        )
    return (row,), None


def _is_mini_app_title(title: str) -> bool:
    """Whether ``title`` names a mini-app shortcut tile rather than a task row."""
    return any(similarity(candidate, title) >= 0.9 for candidate in MINI_APP_TITLES)


def _cluster_index(snapshot: Snapshot) -> dict[int, int]:
    """Map each OCR box to the raw nearest-neighbour cluster that contains it."""
    return {
        id(box): index
        for index, cluster in enumerate(group_row_clusters(snapshot.boxes, snapshot.geometry))
        for box in cluster
    }


def _cluster_identity(row: Row, cluster_of: Mapping[int, int]) -> int | None:
    """The one raw cluster a split row came from, or ``None`` when it spans two."""
    clusters = {cluster_of.get(id(box)) for box in row.boxes}
    if len(clusters) != 1:
        return None
    return clusters.pop()


def _rows_by_cluster(rows: Sequence[Row], cluster_of: Mapping[int, int]) -> dict[int, list[Row]]:
    """Group the split rows back onto the raw card clusters they came from."""
    grouped: dict[int, list[Row]] = {}
    for row in rows:
        cluster = _cluster_identity(row, cluster_of)
        if cluster is not None:
            grouped.setdefault(cluster, []).append(row)
    return grouped


def _claimed_title_decision(
    snapshot: Snapshot,
    row: Row,
    catalogue: TaskCatalogue,
    action_labels: Sequence[str],
) -> tuple[str, str | None, TaskDecision, TaskPolicyContext] | None:
    """Read a claimed card's title and keep its catalogue decision.

    Only the title names the row's family. The first candidate is the title
    line; a wrapped title is split across two OCR boxes in the same row band
    (``Check in to win Shopping`` / ``credits``), so the joined candidates are
    tried only when none of the continuation boxes is itself a catalogued label.
    A recognised *subtitle* never promotes an unknown line above it into a title.
    """
    candidates = _title_candidates(row, None, action_labels)
    if not candidates:
        return None
    wrapped = _joined_known_title(candidates)
    if wrapped is not None:
        joined_title, consumed = wrapped
        joined_subtitle = ' '.join(box.text.strip() for box in candidates[consumed:] if box.text.strip()) or None
        joined_context = _policy_context(
            snapshot,
            row,
            candidates,
            title_elements=tuple(box.text for box in candidates[:consumed]),
        )
        joined_decision = catalogue.decide(joined_title, context=joined_context)
        if joined_decision.rule is not None:
            return joined_title, joined_subtitle, joined_decision, joined_context
    title = candidates[0].text.strip()
    subtitle = _copy_text(candidates)[1]
    policy_context = _policy_context(snapshot, row, candidates)
    decision = catalogue.decide(title, context=policy_context)
    if decision.rule is not None:
        return title, subtitle, decision, policy_context

    if len(candidates) < 2:
        return None
    if any(catalogue.decide(box.text.strip()).rule is not None for box in candidates[1:]):
        return None
    joined = ' '.join(' '.join(box.text.split()) for box in candidates)
    joined_context = _policy_context(snapshot, row, candidates, title_elements=(joined,))
    joined_decision = catalogue.decide(joined, context=joined_context)
    if joined_decision.rule is None:
        return None
    return joined, None, joined_decision, joined_context


def row_has_claimed_marker(row: Row) -> bool:
    """Whether ``row`` itself carries a drawn claim marker or a completed badge.

    A verification read has no second sample to promote an actionless card, so
    it may only call a row claimed when the row itself proves it. This is the
    same positive-marker rule the roster reader applies to one card (#195).
    """
    return _has_claimed_marker(row, (row,))


def _has_claimed_marker(row: Row, rows: Sequence[Row]) -> bool:
    """Whether the card itself carries positive proof it is already claimed.

    A missing action is not proof. A drawn check/``Claimed`` label or a
    completed ``N/N`` progress badge is; both belong to this card's own raw
    cluster, never a neighbouring row (#195).
    """
    cards = (row, *(candidate for candidate in rows if candidate is not row))
    for card in cards:
        badge = find_progress_badge(card)
        if badge is not None and badge.complete and badge.box.score >= DEFAULT_MIN_OCR_SCORE:
            return True
        for box in card.boxes:
            if box.score < DEFAULT_MIN_OCR_SCORE:
                continue
            if normalize(box.text) in _CLAIMED_MARKER_WORDS:
                return True
    return False


def _claimed_roster_entry(
    snapshot: Snapshot,
    row: Row,
    catalogue: TaskCatalogue,
    action_labels: Sequence[str],
    *,
    rows: Sequence[Row],
    tolerance: float,
) -> RosterEntry | None:
    """Turn one claimed card into a non-dispatchable roster row (#150).

    The card must carry a catalogued title and readable copy below it in its own
    raw cluster. A bare title is a partial render, not a claimed row: that keeps
    #120's "a title before its control is not a row" rule intact. The title must
    also sit above that copy rather than being another row's subtitle, and the
    streak card remains the dedicated sign-in surface, never a claimed task row.

    Merely lacking an action is not a claim (#195): a mid-render card paints its
    title and subtitle before its control. The row is returned as an unclaimed
    one-sample candidate unless it carries a drawn completion marker or a
    completed progress badge; a second settled sample promotes the candidate.
    """
    found = _claimed_title_decision(snapshot, row, catalogue, action_labels)
    if found is None:
        return None
    title, subtitle, decision, policy_context = found
    if _row_has_text(row, STREAK_MARKER) or normalize(title) == normalize(STREAK_MARKER):
        return None
    if _is_mini_app_title(title):
        # The shortcut strip below the task rows is never a claimed task card.
        return None
    if not _has_claimed_card_structure(
        snapshot,
        row,
        decision=decision,
        catalogue=catalogue,
        action_labels=action_labels,
        rows=rows,
        tolerance=tolerance,
    ):
        return None
    return RosterEntry(
        title=title,
        subtitle=subtitle,
        action=None,
        progress=find_progress_badge(row),
        decision=decision,
        row=row,
        policy_context=policy_context,
        claimed=_has_claimed_marker(row, rows),
        claim_samples=1,
    )


def _is_other_family_title(
    text: str,
    *,
    decision: TaskDecision,
    catalogue: TaskCatalogue,
) -> bool:
    """Whether ``text`` names another family rather than this card's subtitle.

    A subtitle can contain a generic deny word (``Coins deal on viewed, in-cart
    items`` under ``Browse recently viewed items``). Read as a title, that line
    matches the ``cart`` deny rule; read as the card's subtitle it is legitimate
    copy. An allowed catalogue title always wins as another family, and a deny
    line does too when the card's own title cannot own it.
    """
    other = catalogue.decide(text.strip())
    if other.rule is None or other.rule == decision.rule:
        return False
    if other.spec is not None:
        return True
    owned = catalogue.decide(decision.title, subtitle=text.strip())
    return owned.rule != decision.rule


def _same_row_card_copy(
    row: Row,
    *,
    decision: TaskDecision,
    catalogue: TaskCatalogue,
    action_labels: Sequence[str],
) -> bool | None:
    """Whether this row itself carries a claimed card's subtitle/reward/badge.

    ``None`` means the row only names a title. ``False`` means the row also
    absorbed a *different* catalogue family's title, so it is a split failure
    rather than a card. A subtitle that belongs to the same family (for example
    ``Finish today's check-in`` under ``Daily check-in``) is legitimate copy.
    """
    candidates = _title_candidates(row, None, action_labels)
    title_box = candidates[0] if candidates else None
    found = False
    for box in row.boxes:
        if box is title_box or box.score < DEFAULT_MIN_OCR_SCORE:
            continue
        if _is_action_text(box.text, action_labels):
            continue
        if (
            parse_progress_badge(box.text) is not None
            or _is_reward_text(box.text)
            or normalize(box.text) in _CHECKMARK_WORDS
        ):
            found = True
            continue
        if not any(character.isalpha() for character in box.text):
            continue
        if _is_other_family_title(box.text, decision=decision, catalogue=catalogue):
            return False
        found = True
    return found if found else None


def _is_lower_line_of_previous_card(
    snapshot: Snapshot,
    row: Row,
    *,
    decision: TaskDecision,
    catalogue: TaskCatalogue,
    action_labels: Sequence[str],
    rows: Sequence[Row],
    tolerance: float,
) -> bool:
    """Whether ``row`` sits directly below a title rather than naming one.

    A same-family line above is this card's subtitle, and any non-action title
    directly above makes the candidate a subtitle too. An action-bearing line
    above belongs to an earlier card, so a claimed row may follow it.
    """
    try:
        index = rows.index(row)
    except ValueError:
        return False
    for prior in reversed(rows[:index]):
        gap = row.top - prior.bottom
        if gap > tolerance:
            break
        prior_found = _claimed_title_decision(snapshot, prior, catalogue, action_labels)
        if prior_found is None:
            continue
        prior_decision = prior_found[2]
        if prior_decision.rule == decision.rule:
            return True
        if find_action_in_row(prior, action_labels) is None:
            return True
    return False


def _has_claimed_card_structure(
    snapshot: Snapshot,
    row: Row,
    *,
    decision: TaskDecision,
    catalogue: TaskCatalogue,
    action_labels: Sequence[str],
    rows: Sequence[Row],
    tolerance: float,
) -> bool:
    """Whether ``row`` is a card title with readable copy beneath it.

    The copy can be in the same OCR row (a short card whose title and subtitle
    share one band) or in the row below it (a wrapped subtitle). A line from a
    *different* catalogue family below the title ends the card: that is another
    row, not this one's subtitle. A line directly above from the same family is
    this card's own subtitle, so the row above is the title; an action-bearing
    line above belongs to an earlier card and does not disqualify a claimed row
    below it. A lone title is a partial render and stays an unconfirmed surface.
    """
    try:
        index = rows.index(row)
    except ValueError:
        return False

    if _is_lower_line_of_previous_card(
        snapshot,
        row,
        decision=decision,
        catalogue=catalogue,
        action_labels=action_labels,
        rows=rows,
        tolerance=tolerance,
    ):
        return False

    same_row = _same_row_card_copy(
        row,
        decision=decision,
        catalogue=catalogue,
        action_labels=action_labels,
    )
    if same_row is not None:
        return same_row

    for later in rows[index + 1 :]:
        gap = later.top - row.bottom
        if gap > tolerance:
            break
        if find_action_in_row(later, action_labels) is not None:
            continue
        later_found = _claimed_title_decision(snapshot, later, catalogue, action_labels)
        if later_found is not None:
            if later_found[2].rule == decision.rule:
                return True
            if not _is_other_family_title(later_found[0], decision=decision, catalogue=catalogue):
                # The lower line is this card's subtitle, not another task.
                return True
            break
        if _has_card_copy(later, action_labels):
            return True
    return False


def _has_card_copy(row: Row, action_labels: Sequence[str]) -> bool:
    """Whether a claimed card's lower line is subtitle, reward or progress copy."""
    for box in row.boxes:
        if box.score < DEFAULT_MIN_OCR_SCORE or _is_action_text(box.text, action_labels):
            continue
        if (
            parse_progress_badge(box.text) is not None
            or _is_reward_text(box.text)
            or normalize(box.text) in _CHECKMARK_WORDS
        ):
            return True
        if any(character.isalpha() for character in box.text):
            return True
    return False


def _streak_roster_entry(
    snapshot: Snapshot,
    rows: Sequence[Row],
    catalogue: TaskCatalogue,
    action_labels: Sequence[str],
) -> tuple[RosterEntry | None, set[int]]:
    """Read the Daily coins card with its own Collect control, never a task GO."""
    for index, header in enumerate(rows):
        if not _row_has_text(header, STREAK_MARKER):
            continue
        limit = header.top + header.height * STREAK_CARD_HEIGHT_RATIO
        card_rows = [header]
        consumed = {index}
        for following in range(index + 1, len(rows)):
            row = rows[following]
            if row.center_y > limit or _is_task_boundary(row, action_labels):
                break
            card_rows.append(row)
            consumed.add(following)
        card = Row(tuple(box for row in card_rows for box in row.boxes))
        control = find_action_in_row(card, STREAK_CONTROL_LABELS)
        if control is None and len(card_rows) == 1 and not any('worth' in normalize(box.text) for box in card.boxes):
            return None, set()
        _, subtitle = _title_and_subtitle(card, control, STREAK_CONTROL_LABELS)
        candidates = _title_candidates(card, control, STREAK_CONTROL_LABELS)
        policy_context = _policy_context(
            snapshot,
            card,
            candidates,
            action=control,
            title_elements=(STREAK_MARKER,),
        )
        return RosterEntry(
            title=STREAK_MARKER,
            subtitle=subtitle,
            action=control,
            progress=None,
            decision=catalogue.decide(STREAK_MARKER, subtitle=subtitle, context=policy_context),
            row=card,
            policy_context=policy_context,
        ), consumed
    return None, set()


def _is_task_boundary(row: Row, action_labels: Sequence[str]) -> bool:
    return find_action_in_row(row, action_labels) is not None or any(
        _known_title_in_text(box.text) is not None for box in row.boxes if box.score >= DEFAULT_MIN_OCR_SCORE
    )


def _row_has_text(row: Row, label: str) -> bool:
    return any(
        box.score >= DEFAULT_MIN_OCR_SCORE and similarity(label, box.text) >= DEFAULT_MIN_SCORE for box in row.boxes
    )


def _title_phrase_is_title_case(text: str, title: str) -> bool:
    """Whether ``title`` appears in ``text`` as a title, not a lowercase phrase.

    The restyled 2026-12-04 card says ``Never miss your daily check-in!``. That
    lowercase sentence contains the words of the ``Daily check-in`` task title,
    but it is the notifications card's own subtitle, not a swallowed row. A
    genuine merged title keeps the app's title casing (``Turn on
    notifications``, ``Prize Land``), so requiring the matched phrase to start
    with a capital separates the two without lowering the split guard.
    """
    normalized_text = ' '.join(unicodedata.normalize('NFKC', text).split())
    normalized_title = ' '.join(unicodedata.normalize('NFKC', title).split())
    pattern = re.compile(rf'(?<!\w){re.escape(normalized_title)}(?!\w)', re.IGNORECASE)
    return any(match.group()[:1].isupper() for match in pattern.finditer(normalized_text))


def _known_title_in_text(text: str, *, exclude: str | None = None, embedded: bool = False) -> str | None:
    """Return a measured task title named by OCR copy.

    ``embedded`` allows a title to be found inside one box, which is how a
    complete title merged into the container's copy is detected. Callers that
    inspect a candidate *subtitle* leave it off: a legitimate sentence such as
    ``Water your tree in Prize Land`` mentions a mini-app tile without being a
    title box, and must not be split as one.
    """
    for title in _KNOWN_ROW_TITLES:
        if exclude is not None and normalize(title) == normalize(exclude):
            continue
        if similarity(title, text) >= 0.9:
            return title
        if embedded and _title_phrase_is_title_case(text, title):
            return title
    return None


def _title_and_subtitle(
    row: Row,
    action: TextBox | None,
    action_labels: Sequence[str],
) -> tuple[str | None, str | None]:
    return _copy_text(_title_candidates(row, action, action_labels))


def _copy_text(candidates: Sequence[TextBox]) -> tuple[str | None, str | None]:
    """Flatten title/subtitle candidates only for display and report fields."""
    if not candidates:
        return None, None

    title = candidates[0].text.strip()
    if not title:
        return None, None
    subtitle = ' '.join(box.text.strip() for box in candidates[1:] if box.text.strip())
    return title, subtitle or None


@dataclass(frozen=True, slots=True)
class _CardTitle:
    """The title/subtitle resolved from one card's geometry."""

    title: str | None
    subtitle: str | None
    title_boxes: tuple[TextBox, ...]
    subtitle_boxes: tuple[TextBox, ...]
    card_boxes: tuple[TextBox, ...]
    reconstructed: bool


def _card_lines(
    row: Row,
    action: TextBox,
    action_labels: Sequence[str],
    *,
    rows: Sequence[Row],
    index: int,
    cluster_of: Mapping[int, int],
    tolerance: float,
) -> tuple[tuple[TextBox, ...], tuple[TextBox, ...], int]:
    """The text boxes that make up one card, in reading order.

    The action-aware splitter can leave a wrapped title's first line in the row
    above the ``GO``. Only a neighbouring action-less row from the *same raw
    OCR cluster* is joined, and only within the derived row tolerance and with
    horizontal overlap; a different task title or another action ends the card.
    This is geometry, not a fuzzy lookup: the boxes are still matched as text.
    """
    current = _title_candidates(row, action, action_labels)
    prior: list[TextBox] = []
    cluster = _cluster_identity(row, cluster_of)
    if cluster is not None and current:
        anchor = row
        for offset in range(index - 1, max(-1, index - 4), -1):
            previous = rows[offset]
            if _cluster_identity(previous, cluster_of) != cluster:
                break
            if find_action_in_row(previous, action_labels) is not None:
                break
            if _is_task_boundary(previous, action_labels):
                break
            if anchor.top - previous.bottom > tolerance:
                break
            if not _horizontal_overlap(previous, current[0]):
                break
            lines = _title_candidates(previous, None, action_labels)
            if not lines:
                break
            prior = [*lines, *prior]
            anchor = previous
    card_boxes = (*prior, *row.boxes)
    return (*prior, *current), tuple(card_boxes), len(prior)


def _horizontal_overlap(left: Row, right: TextBox) -> bool:
    """Whether ``left``'s text shares a horizontal band with ``right``."""
    _, _, right_edge = right.bbox[:3]
    return min(left.right, right_edge) > max(left.left, right.bbox[0])


def _resolve_card_title(
    candidates: Sequence[TextBox],
    card_lines: Sequence[TextBox],
    current_start: int,
    catalogue: TaskCatalogue,
    card_boxes: Sequence[TextBox],
) -> _CardTitle:
    """Reconstruct a fragmented label from the card's own boxes.

    The shortest catalogue-matchable span wins, so a title that already matches
    on its own is never widened into its subtitle. A span may start above the
    action row (a wrapped title whose tail survived the split) or continue
    below the first line (a title whose prefix survived). When no catalogue
    phrase matches, a fragment is still joined to the lines above it so the
    unknown event carries the whole label rather than the tail.
    """
    boxes = tuple(card_boxes)
    if not candidates:
        return _CardTitle(None, None, (), (), boxes, False)
    first = candidates[0]
    default_subtitle = _join_boxes(candidates[1:])
    default = _CardTitle(first.text.strip(), default_subtitle, (first,), tuple(candidates[1:]), boxes, False)
    wrapped = _joined_known_title(candidates)
    if wrapped is not None:
        title, consumed_count = wrapped
        title_boxes = tuple(candidates[:consumed_count])
        subtitle_boxes = tuple(candidates[consumed_count:])
        return _CardTitle(title, _join_boxes(subtitle_boxes), title_boxes, subtitle_boxes, boxes, True)
    first_decision = catalogue.decide(first.text.strip())
    if first_decision.rule is not None and not first_decision.inferred:
        return default

    wrapped = _joined_catalogue_title(candidates, catalogue)
    if wrapped is not None:
        title, consumed_count = wrapped
        title_boxes = tuple(candidates[:consumed_count])
        subtitle_boxes = tuple(candidates[consumed_count:])
        return _CardTitle(title, _join_boxes(subtitle_boxes), title_boxes, subtitle_boxes, boxes, True)

    first_index = next((position for position, box in enumerate(card_lines) if box is first), current_start)
    count = len(card_lines)
    spans: list[tuple[int, int]] = []
    for start in range(first_index, -1, -1):
        if start < first_index:
            spans.append((start, first_index + 1))
    for end in range(first_index + 2, count + 1):
        spans.append((first_index, end))
    spans.sort(key=lambda span: (span[1] - span[0], span[0]))

    for start, end in spans:
        if start == first_index and not any(
            _looks_like_fragment(box.text) for box in card_lines[first_index + 1 : end]
        ):
            # A later line is the card's subtitle unless it reads as a wrapped
            # title continuation. Do not widen a whole unknown title into a
            # subtitle that happens to match a deny or allow phrase (#220).
            continue
        joined = _strip_dangling_quote(_join_boxes(card_lines[start:end]))
        decision = catalogue.decide(joined)
        if decision.rule is None or decision.inferred:
            continue
        consumed = tuple(box for box in card_lines[start:end] if box in candidates)
        remaining = tuple(candidates[len(consumed) :]) if consumed else tuple(candidates[1:])
        return _CardTitle(
            joined,
            _join_boxes(remaining),
            tuple(card_lines[start:end]),
            remaining,
            boxes,
            True,
        )

    fragment_index = _fragment_index(candidates)
    if fragment_index is not None:
        stop = next(
            (position for position, box in enumerate(card_lines) if box is candidates[fragment_index]),
            first_index,
        )
        title_boxes = tuple(card_lines[: stop + 1]) if current_start else tuple(candidates[: fragment_index + 1])
        title = _strip_dangling_quote(_join_boxes(title_boxes))
        subtitle_boxes = tuple(candidates[fragment_index + 1 :])
        return _CardTitle(title, _join_boxes(subtitle_boxes), title_boxes, subtitle_boxes, boxes, True)
    return default


def _fragment_index(candidates: Sequence[TextBox]) -> int | None:
    """The first candidate that reads as a tail, not a whole label."""
    for index, box in enumerate(candidates):
        if _looks_like_fragment(box.text):
            return index
    return None


def _looks_like_fragment(text: str) -> bool:
    """Whether OCR text is a tail rather than a complete title.

    The measured tails start lower-case (``for you!``) or end in a stray quote
    (``Recap"``). A normal title/subtitle does neither. The rule deliberately
    does not guess from length alone: ``Invent a new task`` is a whole unknown
    title, not a fragment to join to its neighbour.
    """
    stripped = text.strip()
    folded = normalize(stripped)
    if not folded or _whole_known_title(stripped) is not None:
        return False
    if stripped[0].islower():
        return True
    return stripped[-1] in '"\u201d\u2019' and len(folded.split()) <= 4


def _join_boxes(boxes: Sequence[TextBox]) -> str | None:
    """Join text boxes in reading order; ``None`` when there is no text."""
    joined = ' '.join(box.text.strip() for box in boxes if box.text.strip())
    return joined or None


def _strip_dangling_quote(text: str | None) -> str:
    """Drop an unmatched closing quote left by a tail fragment."""
    if text is None:
        return ''
    stripped = text.strip()
    if stripped and stripped[-1] in '"\u201d' and stripped.count(stripped[-1]) % 2 == 1:
        return stripped[:-1].rstrip()
    return stripped


def _card_rect(boxes: Sequence[TextBox], snapshot: Snapshot) -> Rect | None:
    """The card's own pixel rectangle, clamped to the frame."""
    if not boxes:
        return None
    left = round(min(box.bbox[0] for box in boxes))
    top = round(min(box.bbox[1] for box in boxes))
    right = round(max(box.bbox[2] for box in boxes))
    bottom = round(max(box.bbox[3] for box in boxes))
    left = max(0, min(left, snapshot.width))
    top = max(0, min(top, snapshot.height))
    right = max(0, min(right, snapshot.width))
    bottom = max(0, min(bottom, snapshot.height))
    if right <= left or bottom <= top:
        return None
    return left, top, right, bottom


def _joined_catalogue_title(
    candidates: Sequence[TextBox],
    catalogue: TaskCatalogue,
) -> tuple[str, int] | None:
    """A catalogue alias formed by leading OCR boxes, and how many it used.

    ``TASK_TITLES`` is the measured title list, but the catalogue also carries
    aliases such as ``Each correct answer grants you`` and ``Browse, shop and
    save``. Joining only when at least one later box is a fragment would leave
    those capitalized continuations split (#220). A later box that already
    names a catalogue family on its own is still a subtitle or neighbour, not a
    continuation, so it is never absorbed into this title.
    """
    if len(candidates) < 2:
        return None
    for consumed in range(2, len(candidates) + 1):
        later = candidates[1:consumed]
        if any(catalogue.decide(box.text.strip()).rule is not None for box in later):
            continue
        joined = _join_boxes(candidates[:consumed])
        if joined is None:
            continue
        decision = catalogue.decide(joined)
        if not decision.allowed or decision.inferred:
            continue
        return joined, consumed
    return None


def _joined_known_title(candidates: Sequence[TextBox]) -> tuple[str, int] | None:
    """The full known title formed by leading OCR boxes, and how many it used.

    The 2026-11-30 card wraps ``Check in to win Shopping`` / ``credits`` across
    two boxes. Joining them before the catalogue lookup keeps the row's family
    and its reported title whole, instead of reading a fragment as the title.
    Only a leading fragment that is a strict prefix of a known *task* title is
    joined, so a subtitle is never promoted into the title.
    """
    if not candidates:
        return None
    first = normalize(candidates[0].text)
    for title in TASK_TITLES:
        full = normalize(title)
        if full == first or not full.startswith(first):
            continue
        joined = ''
        for index, box in enumerate(candidates):
            joined = f'{joined} {box.text.strip()}'.strip()
            if normalize(joined) == full:
                return title, index + 1
            if len(normalize(joined)) >= len(full):
                break
    return None


def _policy_context(
    snapshot: Snapshot,
    row: Row,
    candidates: Sequence[TextBox],
    *,
    action: TextBox | None = None,
    title_elements: tuple[str, ...] | None = None,
    subtitle_elements: tuple[str, ...] | None = None,
) -> TaskPolicyContext:
    """Keep row-owned OCR elements separate from the rest of the frame.

    A row's own copy is confined to its action's vertical band. A box that the
    splitter has not detached yet but that sits outside that band is treated as
    a neighbouring element too, which is what stops the mini-app strip below a
    row from becoming the row's subtitle even when the splitter regresses.
    """
    owned = {id(box) for box in row.boxes}
    neighbouring = [box.text for box in snapshot.boxes if id(box) not in owned and box.score >= DEFAULT_MIN_OCR_SCORE]
    if action is not None:
        tolerance = row_tolerance(snapshot.boxes, snapshot.geometry)
        neighbouring.extend(
            box.text
            for box in row.boxes
            if box.score >= DEFAULT_MIN_OCR_SCORE and abs(box.center[1] - action.center[1]) > tolerance
        )
    return TaskPolicyContext(
        title_elements=title_elements if title_elements is not None else ((candidates[0].text,) if candidates else ()),
        subtitle_elements=(
            subtitle_elements if subtitle_elements is not None else tuple(box.text for box in candidates[1:])
        ),
        neighbouring_elements=tuple(neighbouring),
    )


def _title_candidates(
    row: Row,
    action: TextBox | None,
    action_labels: Sequence[str],
) -> tuple[TextBox, ...]:
    return tuple(
        box
        for box in row.boxes
        if (action is None or box is not action)
        and not _is_action_text(box.text, action_labels)
        and parse_progress_badge(box.text) is None
        and any(character.isalpha() for character in box.text)
        and not _is_reward_text(box.text)
    )


def _is_action_text(text: str, action_labels: Sequence[str]) -> bool:
    return any(similarity(label, text) >= DEFAULT_MIN_SCORE for label in action_labels)


def _is_reward_text(text: str) -> bool:
    return bool(_REWARD.match(text)) or normalize(text) in _REWARD_WORDS


def _without_destination_family(corpus: PopupCorpus) -> PopupCorpus:
    """Remove the family that would close the boost destination itself.

    It is named by family rather than by its anchor so a renamed sheet header
    (``Coins boost`` -> ``Earn more coins``) cannot make the sweep close the
    list it just opened (issue #183).
    """
    families = tuple(family for family in corpus.families if family.family != 'coins_boost_sheet')
    if len(families) == len(corpus.families):
        return corpus
    return replace(corpus, families=families)


def _capture(source: CaptureSource) -> Snapshot:
    if callable(source):
        return source()
    return source.capture()
