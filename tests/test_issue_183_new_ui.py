"""The 2026-11-29 app UI change: ``Earn more coins`` and the inline summary (#183).

The measured failure was not a code regression: the app renamed the boost sheet
header, recoloured ``GO`` and turned the coin page's task list into a four-row
summary. These tests replay the new and old layouts through the real
classifier, roster reader and browse executor. They do not reach a device.

The two new PNG fixtures are live full-frame captures from 2026-11-29, masked
for account data: the sheet has the `Earn more coins` header and the pale-yellow
`GO` controls, and the inline page is the four-row summary with no row actions.
Their provenance and the limits of what they prove are recorded in
``tests/data/flows/README.md``.
"""

from __future__ import annotations

import random
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from PIL import Image

from aliexpress_coins.control.controller import Controller
from aliexpress_coins.control.popups import PopupCorpus, load_popup_corpus
from aliexpress_coins.perception.geometry import DeviceGeometry
from aliexpress_coins.perception.layout import ProgressBadge, Row, find_action_in_row, group_rows
from aliexpress_coins.perception.ocr import RapidOcrEngine
from aliexpress_coins.perception.snapshot import Snapshot, TextBox
from aliexpress_coins.perception.state import ScreenState
from aliexpress_coins.runner.engine import RunContext, _recheck_acted_row, _unreadable_plan_reason
from aliexpress_coins.runner.safety import find_dangerous_controls
from aliexpress_coins.runner.state import DailyStateStore
from aliexpress_coins.tasks.browse import (
    BrowseOutcome,
    _evidence,
    find_task_row,
    run_browse_task,
)
from aliexpress_coins.tasks.browse import (
    _trusted_surface as browse_trusted_surface,
)
from aliexpress_coins.tasks.browse import (
    _verdict as browse_verdict,
)
from aliexpress_coins.tasks.catalogue import TaskCatalogue, load_task_catalogue
from aliexpress_coins.tasks.discovery import (
    BoostList,
    DiscoveryRoute,
    collect_roster,
    enumerate_roster,
    open_boost_list,
)
from aliexpress_coins.tasks.dispatch import DispatchGate
from aliexpress_coins.tasks.notifications import _row_verdict as notifications_row_verdict
from aliexpress_coins.tasks.quiz import _row_verdict as quiz_row_verdict
from aliexpress_coins.tasks.quiz import _trusted_surface as quiz_trusted_surface
from aliexpress_coins.tasks.shortcut import _action_for, _is_coin_page_surface
from aliexpress_coins.tasks.surface import (
    BOOST_MARKER,
    BOOST_MARKER_CURRENT,
    INLINE_SUMMARY_MARKER,
    Surface,
    SurfaceRoute,
    _row_has_readable_title,
    classify_surface,
    contains_text,
    is_boost_page,
    is_inline_summary,
    is_product_detail,
    is_task_surface,
)

ROOT = Path(__file__).resolve().parents[1]
FLOWS = ROOT / 'tests' / 'data' / 'flows'
STATES = ROOT / 'tests' / 'data' / 'states'
CATALOGUE_PATH = ROOT / 'specs' / 'tasks.yaml'
CORPUS_PATH = ROOT / 'specs' / 'popups.yaml'
CAPTURED_AT = datetime(2026, 11, 29, 19, 24, tzinfo=UTC)
NEW_SHEET = FLOWS / 'earn_more_coins_issue_183_sheet.png'
INLINE_SUMMARY = FLOWS / 'inline_summary_issue_183.png'
OLD_ALL_CLAIMED = FLOWS / 'old_inline_all_claimed_issue_183.png'
OLD_SHEET = STATES / 'boost.png'
OLD_INLINE = STATES / 'coins.png'


class _RecordingDevice:
    """The input seam: record taps and swipes instead of spawning adb."""

    def __init__(self) -> None:
        self.taps: list[tuple[int, int]] = []
        self.swipes: list[tuple[int, int, int, int, int]] = []

    def tap(self, x: int, y: int) -> None:
        self.taps.append((x, y))

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int) -> None:
        self.swipes.append((x1, y1, x2, y2, duration_ms))


class _Capture:
    """A scripted frame sequence that holds its last frame once exhausted."""

    def __init__(self, frames: Sequence[Snapshot]) -> None:
        if not frames:
            raise ValueError('a capture sequence needs at least one frame')
        self._frames = tuple(frames)
        self._index = 0

    def capture(self) -> Snapshot:
        frame = self._frames[min(self._index, len(self._frames) - 1)]
        self._index += 1
        return frame


class _SteppingClock:
    """An injected clock that advances on every read and sleep."""

    def __init__(self, step: float = 1.0) -> None:
        self.value = 0.0
        self.step = step

    def __call__(self) -> float:
        current = self.value
        self.value += self.step
        return current

    def sleep(self, seconds: float) -> None:
        self.value += seconds


class _RouteRecorder:
    """The route seam: record each intent the executor fires."""

    def __init__(self) -> None:
        self.routes: list[SurfaceRoute] = []

    def __call__(self, route: SurfaceRoute) -> None:
        self.routes.append(route)


def _box(
    text: str,
    left: float,
    top: float,
    right: float,
    bottom: float,
    score: float = 0.99,
) -> TextBox:
    return TextBox(
        text=text,
        box=((left, top), (right, top), (right, bottom), (left, bottom)),
        score=score,
    )


def _snapshot(*boxes: TextBox, size: tuple[int, int] = (1200, 2000)) -> Snapshot:
    return Snapshot(
        image=Image.new('RGB', size, 'white'),
        boxes=boxes,
        captured_at=CAPTURED_AT,
        geometry=DeviceGeometry.from_frame(*size, density=240, sdk=35),
    )


def _load(path: Path, engine: RapidOcrEngine) -> Snapshot:
    with Image.open(path) as opened:
        image = opened.convert('RGB')
    return Snapshot(
        image=image,
        boxes=engine.read(image),
        captured_at=CAPTURED_AT,
        geometry=DeviceGeometry.from_frame(image.width, image.height, density=240, sdk=35),
    )


def _controller(device: _RecordingDevice, frame: Snapshot) -> Controller:
    return Controller.from_frame(device, frame, rng=random.Random(0))


def _task_row(title: str, top: int, *, badge: str | None = None) -> tuple[TextBox, ...]:
    boxes = [
        _box(title, 80, top, 700, top + 40),
        _box('GO', 980, top + 31, 1040, top + 61),
    ]
    if badge is not None:
        boxes.append(_box(badge, 900, top, 1000, top + 30))
    return tuple(boxes)


def _sheet_frame(row_sets: Sequence[Sequence[TextBox]], fill: str) -> Snapshot:
    boxes = [_box(BOOST_MARKER_CURRENT, 100, 10, 500, 40)]
    for row in row_sets:
        boxes.extend(row)
    return replace(_snapshot(*boxes), image=Image.new('RGB', (1200, 2000), fill))


@pytest.fixture(scope='module')
def engine() -> RapidOcrEngine:
    return RapidOcrEngine()


@pytest.fixture(scope='module')
def catalogue() -> TaskCatalogue:
    return load_task_catalogue(CATALOGUE_PATH)


@pytest.fixture(scope='module')
def corpus() -> PopupCorpus:
    return load_popup_corpus(CORPUS_PATH)


@pytest.fixture(scope='module')
def frames(engine: RapidOcrEngine) -> dict[str, Snapshot]:
    return {
        'new_sheet': _load(NEW_SHEET, engine),
        'old_sheet': _load(OLD_SHEET, engine),
        'summary': _load(INLINE_SUMMARY, engine),
        'old_inline': _load(OLD_INLINE, engine),
        'old_all_claimed': _load(OLD_ALL_CLAIMED, engine),
    }


def test_the_new_header_names_the_sheet_and_the_old_header_still_does(frames: dict[str, Snapshot]) -> None:
    new_sheet = frames['new_sheet']
    old_sheet = frames['old_sheet']

    assert contains_text(new_sheet, BOOST_MARKER_CURRENT)
    assert BOOST_MARKER_CURRENT == 'Earn more coins'
    assert is_boost_page(new_sheet)
    assert classify_surface(new_sheet) is Surface.BOOST_PAGE
    # The staged-rollout fallback: the old layout is still a boost page.
    assert contains_text(old_sheet, BOOST_MARKER)
    assert is_boost_page(old_sheet)
    assert classify_surface(old_sheet) is Surface.BOOST_PAGE


def test_earn_more_opens_the_new_sheet_and_reads_its_rows(
    frames: dict[str, Snapshot],
    corpus: PopupCorpus,
    catalogue: TaskCatalogue,
) -> None:
    summary = frames['summary']
    sheet = frames['new_sheet']
    device = _RecordingDevice()
    clock = _SteppingClock()

    opened = open_boost_list(
        _controller(device, summary),
        _Capture((summary, sheet, sheet, sheet)),
        corpus,
        timeout=5,
        interval=1,
        clock=clock,
        sleep=clock.sleep,
    )

    assert opened.route is DiscoveryRoute.BOOST
    assert opened.tap is not None
    assert opened.tap_attempts == 1
    roster = enumerate_roster(opened.snapshot, catalogue, route=opened.route)
    assert roster.titles == (
        'Take the coins quiz',
        'Explore sponsored items',
        'Browse surprise items',
        'Place an order on this page',
    )
    assert roster.count == 4
    assert roster.surface_variant is None


def test_a_recoloured_go_is_resolved_by_its_label_not_its_colour(frames: dict[str, Snapshot]) -> None:
    sheet = frames['new_sheet']
    image = sheet.image.convert('RGB')

    rows = group_rows(sheet.boxes, sheet.geometry)
    actions = [action for row in rows if (action := find_action_in_row(row)) is not None]
    # The live frame's pale-yellow control is read as GO, GD or OD. At least the
    # three drawable task rows must resolve; the fourth row's control sits at the
    # screen edge and was not captured by OCR in this frame.
    assert len(actions) >= 3
    readings = {action.text.strip().casefold() for action in actions}
    assert readings <= {'go', 'g0', 'gd', 'od'}
    assert readings & {'gd', 'od'}

    # Prove the fixture really is recoloured: sample the button's left edge,
    # away from the glyph, and require a pale-yellow field rather than the old
    # red one. The production code never reads this pixel.
    sample = actions[0]
    left = round(sample.bbox[0] - 8)
    middle = round((sample.bbox[1] + sample.bbox[3]) / 2)
    red, green, blue = cast(tuple[int, int, int], image.getpixel((left, middle)))
    assert red > 220
    assert green > 150
    assert blue < 200
    assert not (red > 200 and green < 100)


def test_the_new_sheet_is_read_past_its_first_screenful(catalogue: TaskCatalogue) -> None:
    first = _sheet_frame(
        (
            _task_row('Daily check-in', 200),
            _task_row('Explore sponsored items', 400, badge='0/6'),
        ),
        'white',
    )
    second = _sheet_frame(
        (
            _task_row('Browse surprise items', 200, badge='0/2'),
            _task_row('View Super discounts', 400),
        ),
        '#e8e8e8',
    )

    roster = collect_roster(
        _controller(_RecordingDevice(), first),
        _Capture((second, second, second, second)),
        catalogue,
        first,
    )

    assert roster.titles == (
        'Daily check-in',
        'Explore sponsored items',
        'Browse surprise items',
        'View Super discounts',
    )
    assert roster.count == 4
    assert roster.scroll_count >= 1
    assert roster.enumeration_complete is False  # no real swipe changed the synthetic geometry


def test_the_inline_summary_is_identified_and_is_not_a_dispatch_source(
    frames: dict[str, Snapshot],
    catalogue: TaskCatalogue,
) -> None:
    summary = frames['summary']

    assert contains_text(summary, INLINE_SUMMARY_MARKER)
    assert is_inline_summary(summary)
    assert classify_surface(summary) is Surface.INLINE_SUMMARY
    assert not is_task_surface(summary)

    roster = enumerate_roster(summary, catalogue, route=DiscoveryRoute.INLINE)
    assert roster.inline_summary is True
    assert roster.count == 4
    assert roster.dispatchable_entries == ()
    assert roster.nothing_available
    assert roster.incomplete is True
    assert roster.warning is not None
    assert 'entry point' in roster.warning
    assert roster.as_dict()['inline_summary'] is True


def test_an_old_all_claimed_page_is_not_redispatched_even_if_it_looks_like_the_summary(
    frames: dict[str, Snapshot],
    catalogue: TaskCatalogue,
) -> None:
    """Accept and pin the old-layout all-claimed limitation (#183 review).

    The old page can also carry a ``Days streak`` caption and, once every row is
    claimed, no ``GO``. It therefore satisfies the structural summary test. No
    work is lost because there is no action to dispatch, but the page is marked
    incomplete rather than called a finished day. This is the accepted
    consequence of supporting both layouts without a new unique summary marker.
    """
    old_claimed = frames['old_all_claimed']

    assert is_inline_summary(old_claimed)
    assert classify_surface(old_claimed) is Surface.INLINE_SUMMARY
    roster = enumerate_roster(old_claimed, catalogue, route=DiscoveryRoute.INLINE)
    assert roster.dispatchable_entries == ()
    assert roster.inline_summary is True
    assert roster.incomplete is True


def test_the_old_inline_page_is_still_a_dispatchable_roster(
    frames: dict[str, Snapshot],
    catalogue: TaskCatalogue,
) -> None:
    old_inline = frames['old_inline']

    assert not is_inline_summary(old_inline)
    assert is_task_surface(old_inline)
    assert classify_surface(old_inline) is Surface.ROWS_PRESENT

    roster = enumerate_roster(old_inline, catalogue, route=DiscoveryRoute.INLINE)
    assert roster.inline_summary is False
    assert roster.dispatchable_entries
    keys = {entry.key for entry in roster.dispatchable_entries}
    assert {'sponsored_items', 'surprise_items'} <= keys


def test_a_summary_frame_fails_a_browse_dispatch_before_tapping(
    frames: dict[str, Snapshot],
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
    tmp_path: Path,
) -> None:
    summary = frames['summary']
    old_roster = enumerate_roster(frames['old_inline'], catalogue, route=DiscoveryRoute.INLINE)
    entry = next(candidate for candidate in old_roster.entries if candidate.key == 'sponsored_items')
    authorized = DispatchGate(catalogue, surface='inline_summary').authorize(entry)
    device = _RecordingDevice()
    clock = _SteppingClock()
    state = DailyStateStore(tmp_path / 'state', clock=lambda: CAPTURED_AT)
    routes = _RouteRecorder()

    result = run_browse_task(
        _controller(device, summary),
        _Capture((summary,)),
        corpus,
        state,
        authorized,
        navigate=routes,
        snapshot=summary,
        load_timeout=1.0,
        arrival_timeout=1.0,
        return_timeout=1.0,
        clock=clock,
        sleep=clock.sleep,
    )

    assert result.outcome is BrowseOutcome.FAILED
    assert result.verification == 'task_surface_unavailable'
    assert result.recorded is False
    assert device.taps == []
    assert routes.routes == []
    assert state.count('sponsored_items') == 0


def test_the_row_mapping_carries_the_surface_label_and_catalogue_aliases(
    frames: dict[str, Snapshot],
    catalogue: TaskCatalogue,
) -> None:
    roster = enumerate_roster(frames['old_inline'], catalogue, route=DiscoveryRoute.INLINE)
    entry = next(candidate for candidate in roster.entries if candidate.key == 'sponsored_items')

    assert entry.surface_label == entry.title == 'Explore sponsored items'
    assert entry.match_labels[0] == 'Explore sponsored items'
    assert 'Browse, shop and save' in entry.match_labels
    assert len(entry.match_labels) == len(set(entry.match_labels))

    denied = next(
        candidate
        for candidate in enumerate_roster(frames['new_sheet'], catalogue, route=DiscoveryRoute.BOOST).entries
        if candidate.key is None
    )
    assert denied.spec is None
    assert denied.match_labels == (denied.title,)


def test_a_summary_without_earn_more_reports_an_entry_point_not_a_roster(
    frames: dict[str, Snapshot],
    corpus: PopupCorpus,
) -> None:
    summary = frames['summary']
    no_link = replace(
        summary,
        boxes=tuple(box for box in summary.boxes if 'earn more' not in box.text.casefold()),
    )
    clock = _SteppingClock()

    opened = open_boost_list(
        _controller(_RecordingDevice(), no_link),
        _Capture((no_link,)),
        corpus,
        timeout=2,
        interval=1,
        clock=clock,
        sleep=clock.sleep,
    )

    assert opened.route is DiscoveryRoute.INLINE
    assert opened.tap is None
    assert 'entry point' in opened.detail


def test_the_dry_run_names_the_inline_summary_as_unreadable(
    frames: dict[str, Snapshot],
    catalogue: TaskCatalogue,
) -> None:
    roster = enumerate_roster(frames['summary'], catalogue, route=DiscoveryRoute.INLINE)

    reason = _unreadable_plan_reason(
        roster,
        Surface.INLINE_SUMMARY,
        [],
        [],
        [],
        [],
        None,
        ScreenState.PAGE,
        ScreenState.PAGE,
    )

    assert reason is not None
    assert reason.startswith('surface_inline_summary')


def test_an_acted_row_is_not_rechecked_on_the_inline_summary(
    frames: dict[str, Snapshot],
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
) -> None:
    summary = frames['summary']
    no_link = replace(
        summary,
        boxes=tuple(box for box in summary.boxes if 'earn more' not in box.text.casefold()),
    )
    roster = enumerate_roster(frames['old_inline'], catalogue, route=DiscoveryRoute.INLINE)
    entry = next(candidate for candidate in roster.entries if candidate.key == 'sponsored_items')
    clock = _SteppingClock()
    context = cast(
        RunContext,
        SimpleNamespace(
            logger=None,
            capture=_Capture((no_link,)),
            corpus=corpus,
            templates=None,
            catalogue=catalogue,
            config=SimpleNamespace(settle_seconds=0.0),
            clock=clock,
            sleep=clock.sleep,
            scroll_rosters=True,
        ),
    )

    readable, fresh = _recheck_acted_row(context, _controller(_RecordingDevice(), no_link), entry)

    assert readable is False
    assert fresh is None


def test_each_live_sheet_row_resolves_its_own_title_and_action(
    frames: dict[str, Snapshot],
    catalogue: TaskCatalogue,
) -> None:
    sheet = frames['new_sheet']

    # The live sheet's title/button band is wider than the derived tolerance, so
    # `group_rows` alone splits `Take the coins quiz` and `Browse surprise items`
    # from their buttons. `find_task_row` must use the same rejoin as the roster
    # reader, or the executor reads a title row with no action and skips the task.
    roster = enumerate_roster(sheet, catalogue, route=DiscoveryRoute.BOOST)
    entries = {entry.title: entry for entry in roster.entries}
    for title in ('Take the coins quiz', 'Browse surprise items'):
        entry = entries[title]
        assert entry.spec is not None
        row, action, _badge = find_task_row(
            sheet,
            title,
            subtitle_patterns=entry.spec.label_patterns,
        )
        assert row is not None, title
        assert action is not None, title
        assert action.text.strip().casefold() in {'go', 'g0', 'gd', 'od'}
    surprise_spec = entries['Browse surprise items'].spec
    assert surprise_spec is not None
    _, _, surprise_badge = find_task_row(
        sheet,
        'Browse surprise items',
        subtitle_patterns=surprise_spec.label_patterns,
    )
    assert surprise_badge is not None
    assert surprise_badge.text == '0/2'

    evidence = _evidence(sheet, 'Browse surprise items', subtitle_patterns=surprise_spec.label_patterns)
    assert evidence.row is not None
    assert evidence.action is not None
    assert _action_for(sheet, 'Browse surprise items', subtitle_patterns=surprise_spec.label_patterns) is not None


def test_an_orphan_title_never_borrows_an_unrecognised_rows_action(
    catalogue: TaskCatalogue,
) -> None:
    """A title without its own control must not become dispatchable via the next row."""
    frame = _snapshot(
        _box('Daily check-in', 100, 500, 700, 540),
        _box('Mystery task', 100, 600, 700, 640),
        _box('GO', 980, 610, 1040, 650),
    )

    roster = enumerate_roster(frame, catalogue, route=DiscoveryRoute.BOOST)

    assert not any(entry.title == 'Daily check-in' and entry.action is not None for entry in roster.entries)
    assert not any(entry.title == 'Daily check-in' and entry.dispatchable for entry in roster.entries)
    row, action, _badge = find_task_row(frame, 'Daily check-in')
    assert row is not None
    assert action is None


def test_the_inline_summary_cannot_prove_completion(frames: dict[str, Snapshot]) -> None:
    """The summary has no GO, so action absence there is not a completion verdict."""
    summary = frames['summary']
    opened = BoostList(snapshot=summary, route=DiscoveryRoute.INLINE, detail='inline summary')

    assert browse_trusted_surface(opened) is False
    assert quiz_trusted_surface(opened) is False

    browse = browse_verdict(
        summary,
        'Explore sponsored items',
        None,
        trusted=False,
        subtitle_patterns=('Browse, shop and save',),
    )
    assert browse.decisive is False

    quiz = quiz_row_verdict(
        summary,
        'Take the coins quiz',
        trusted=False,
        subtitle_patterns=('Each correct answer grants you',),
    )
    assert quiz.decisive is False

    notifications = notifications_row_verdict(summary, 'Explore sponsored items', trusted=False)
    assert notifications.decisive is False
    # The completion branch remains available only to a trusted sheet; the
    # summary is rejected before that branch in production.
    assert notifications_row_verdict(summary, 'Explore sponsored items', trusted=True).decisive is True

    badge = ProgressBadge(
        completed=0,
        total=6,
        box=_box('0/6', 900, 260, 1000, 290),
    )
    browse_with_badge = browse_verdict(
        summary,
        'Explore sponsored items',
        badge,
        trusted=False,
        subtitle_patterns=('Browse, shop and save',),
    )
    assert browse_with_badge.decisive is False


def test_the_summary_is_still_the_coin_page_for_balance_reads(frames: dict[str, Snapshot]) -> None:
    summary = frames['summary']

    # The summary is entry-only for dispatch, but it is still the coin page the
    # shortcut and sign-in executors read a balance from (#183).
    assert _is_coin_page_surface(summary)
    assert classify_surface(summary) is Surface.INLINE_SUMMARY


def test_a_product_detail_counter_merged_with_review_copy_is_still_detail() -> None:
    # The live surprise product page OCR'd `Item 1/6Review I Color` as one line.
    # The trailing word boundary used to fail, so the page was not recognised as
    # a detail page and its legitimate `Add to cart` banner aborted the run.
    frame = _snapshot(
        _box('Item 1/6Review I Color', 60, 700, 900, 750),
        _box('Add to cart', 60, 1700, 520, 1760),
        _box('Buy now', 620, 1700, 1080, 1760),
    )

    assert is_product_detail(frame)
    assert find_dangerous_controls(frame, task_key='surprise_items') == ()


def test_a_header_badge_and_reward_never_name_a_task_row() -> None:
    action = _box('GO', 980, 520, 1040, 560)
    row = Row(
        (
            _box('Earn more coins', 80, 520, 400, 560),
            _box('0/3', 900, 520, 960, 560),
            _box('+1', 200, 520, 260, 560),
            action,
        )
    )

    assert not _row_has_readable_title(row, action)
