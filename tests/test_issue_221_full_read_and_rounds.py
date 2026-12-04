"""Issue #221: three Super-discount rounds, and a full sheet read from the top.

The round contract is replayed with synthetic frames because the operator's
2026-12-04 screen is the evidence for `0/3`; the 15 s chip and badge are the
same measured shapes the browse tests already use. The coverage half replays the
two live 2026-12-04 sheet frames: a read that starts on the scrolled frame
returns only the lower rows, while the production read restores the top first
and returns both top rows, including `Search for what you love`.

Before (scrolled start, no top proof):

    Daily quiz challenge
    Explore sponsored items
    Browse surprise items

After (production read, top proved):

    Browse this page for 15s to earn
    Search for what you love
    Coupons & shopping credits for you!
    Daily quiz challenge
    Explore sponsored items
    Browse surprise items
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from PIL import Image

from aliexpress_coins.control.controller import Controller, TapRecord
from aliexpress_coins.control.popups import PopupCorpus, load_popup_corpus
from aliexpress_coins.perception.geometry import DeviceGeometry
from aliexpress_coins.perception.ocr import RapidOcrEngine
from aliexpress_coins.perception.snapshot import Snapshot
from aliexpress_coins.runner import engine
from aliexpress_coins.runner.engine import EngineResult, RunContext
from aliexpress_coins.runner.state import DailyStateStore
from aliexpress_coins.tasks import discovery as discovery_module
from aliexpress_coins.tasks.browse import BrowseOutcome, BrowseResult, ChipStatus, run_browse_task
from aliexpress_coins.tasks.catalogue import TaskCatalogue, TaskCategory, load_task_catalogue
from aliexpress_coins.tasks.discovery import (
    BoostList,
    DiscoveryRoute,
    Roster,
    RosterEntry,
    collect_roster,
    discover_roster,
    enumerate_roster,
)
from aliexpress_coins.tasks.dispatch import DispatchGate
from aliexpress_coins.tasks.surface import Surface, SurfaceRoute
from tests.test_runner_engine import (
    _Capture as _EngineCapture,
)
from tests.test_runner_engine import (
    _coin_frame as _engine_coin_frame,
)
from tests.test_runner_engine import (
    _context,
    _seed_other_families,
    _surface,
)
from tests.test_tasks_browse import (
    _box,
    _coin_frame,
    _controller,
    _destination,
    _snapshot,
    _state,
    _SteppingClock,
    _World,
)
from tests.test_tasks_discovery import _Capture as _DiscoveryCapture
from tests.test_tasks_discovery import _controller as _discovery_controller
from tests.test_tasks_discovery import _RecordingDevice

ROOT = Path(__file__).resolve().parents[1]
FLOWS = ROOT / 'tests' / 'data' / 'flows'
CATALOGUE_PATH = ROOT / 'specs' / 'tasks.yaml'
CATALOGUE: TaskCatalogue = load_task_catalogue(CATALOGUE_PATH)
CORPUS: PopupCorpus = load_popup_corpus(ROOT / 'specs' / 'popups.yaml')
CAPTURED_AT = datetime(2026, 12, 4, 11, 52, tzinfo=UTC)
LIVE_TOP = FLOWS / 'earn_more_coins_issue_220_sheet_top.png'
LIVE_SCROLLED = FLOWS / 'earn_more_coins_issue_220_sheet_scrolled.png'


@pytest.fixture(scope='module')
def catalogue() -> TaskCatalogue:
    return CATALOGUE


@pytest.fixture(scope='module')
def corpus() -> PopupCorpus:
    return CORPUS


def _super_discounts_frame(*, badge: str | None = None, with_row: bool = True) -> Snapshot:
    """A Super-discounts card with the measured 15 s subtitle and badge slot."""
    boxes = [_box('Coins boost', 80, 90, 400, 150)]
    if with_row:
        boxes.extend(
            [
                _box('View Super discounts', 60, 420, 700, 470),
                _box('Check out this page for 15 seconds', 60, 480, 700, 520),
                *([] if badge is None else [_box(badge, 980, 430, 1080, 470)]),
                _box('GO', 1000, 480, 1080, 530),
                _box('+1', 200, 540, 300, 580),
            ],
        )
    boxes.extend(
        [
            _box('Place an order on this page', 60, 1000, 500, 1050),
            _box('GO', 1000, 1050, 1080, 1100),
        ],
    )
    return _snapshot(*boxes)


def _authorize(catalogue: TaskCatalogue, frame: Snapshot) -> RosterEntry:
    entry = next(
        entry
        for entry in enumerate_roster(frame, catalogue, route=DiscoveryRoute.BOOST).entries
        if entry.key == 'super_discounts'
    )
    return DispatchGate(catalogue).authorize(entry)


def _run_round(
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
    tmp_path: Path,
    *,
    before_badge: str,
    after_badge: str | None,
    with_row: bool = True,
) -> tuple[BrowseResult, DailyStateStore]:
    world = _World(
        series={
            'boost': (_super_discounts_frame(badge=before_badge),),
            'destination': (
                _destination(chip='12s'),
                _destination(chip='6s'),
                _destination(chip=None),
                _destination(chip=None),
            ),
            'coins': (_coin_frame(),),
            'boost_after': (_super_discounts_frame(badge=after_badge, with_row=with_row),),
        },
        transitions={
            ('boost', 'go'): 'destination',
            ('coins', 'earn more'): 'boost_after',
        },
    )
    state = _state(tmp_path)
    entry = _authorize(catalogue, world.frame)
    result = run_browse_task(
        _controller(world, world.frame),
        world.capture,
        corpus,
        state,
        entry,
        navigate=world.navigate,
        arrival_timeout=1.0,
        load_timeout=1.0,
        chip_interval=0.5,
        return_timeout=2.0,
        return_interval=0.5,
        clock=_SteppingClock(),
        sleep=_SteppingClock().sleep,
    )
    return result, state


def test_the_catalogue_contract_is_three_rounds() -> None:
    spec = CATALOGUE.allowed_by_key('super_discounts')

    assert spec.repeatable is True
    assert spec.max_per_run == 3
    assert spec.wait_seconds == 15
    assert spec.category is TaskCategory.BROWSE_WAIT


@pytest.mark.slow
@pytest.mark.parametrize(
    ('before_badge', 'after_badge', 'verification', 'with_row'),
    [
        ('0/3', '1/3', 'progress_advanced', True),
        ('1/3', '2/3', 'progress_advanced', True),
        ('2/3', None, 'row_gone', False),
    ],
)
def test_each_super_discounts_round_is_verified_by_the_badge_or_the_row_going(
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
    tmp_path: Path,
    before_badge: str,
    after_badge: str | None,
    verification: str,
    with_row: bool,
) -> None:
    result, state = _run_round(
        catalogue,
        corpus,
        tmp_path,
        before_badge=before_badge,
        after_badge=after_badge,
        with_row=with_row,
    )

    assert result.outcome is BrowseOutcome.COMPLETED
    assert result.verification == verification
    assert result.badge_before == before_badge
    assert result.badge_after == after_badge
    assert result.chip is not None
    assert result.chip.status is ChipStatus.CLEARED
    assert result.recorded is True
    assert state.count('super_discounts') == 1


@pytest.mark.slow
def test_a_cleared_view_whose_badge_does_not_advance_is_a_recorded_failure(
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
    tmp_path: Path,
) -> None:
    result, state = _run_round(
        catalogue,
        corpus,
        tmp_path,
        before_badge='0/3',
        after_badge='0/3',
    )

    assert result.outcome is BrowseOutcome.FAILED
    assert result.verification == 'progress_unchanged'
    assert result.detail == "progress_unchanged: expected 1/3, saw 0/3 ('View Super discounts')"
    assert result.chip is not None
    assert result.chip.status is ChipStatus.CLEARED
    assert result.recorded is False
    assert state.count('super_discounts') == 0


@pytest.mark.slow
def test_the_engine_attempts_three_super_discounts_rounds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    frame = _super_discounts_frame()
    roster = enumerate_roster(frame, CATALOGUE, route=DiscoveryRoute.BOOST)
    roster = _with_boost_surface(roster)
    _surface(monkeypatch, roster, frame)
    context = _context(
        tmp_path,
        capture=_EngineCapture(frame, _engine_coin_frame()),
        catalogue=CATALOGUE,
        corpus=CORPUS,
    )
    calls: list[str] = []

    def dispatch(run: RunContext, _controller: Controller, entry: RosterEntry) -> EngineResult:
        calls.append(entry.key or '')
        run.state.record(entry.key or '')
        return EngineResult('completed', 'progress_advanced', 'the badge advanced', True, {'key': entry.key})

    monkeypatch.setattr(engine, '_dispatch_entry', dispatch)
    _seed_other_families(context, CATALOGUE, roster)

    report = engine.run_once(context)

    assert calls == ['super_discounts'] * 3
    assert report.passes == 3
    assert context.state.count('super_discounts') == 3
    assert [task.completed for task in report.tasks] == [True, True, True]


def _with_boost_surface(roster: Roster) -> Roster:
    return replace(roster, surface_variant=Surface.BOOST_PAGE, routes_taken=(SurfaceRoute.SHORTCUT,))


def _load(path: Path, ocr: RapidOcrEngine) -> Snapshot:
    with Image.open(path) as opened:
        image = opened.convert('RGB')
    return Snapshot(
        image=image,
        boxes=ocr.read(image),
        captured_at=CAPTURED_AT,
        geometry=DeviceGeometry.from_frame(image.width, image.height, density=240, sdk=35),
    )


def _discovery_device(frame: Snapshot) -> tuple[_RecordingDevice, Controller]:
    device = _RecordingDevice()
    return device, _discovery_controller(device, frame)


def test_the_two_live_sheet_frames_show_the_rows_a_scrolled_start_misses() -> None:
    ocr = RapidOcrEngine()
    top = _load(LIVE_TOP, ocr)
    scrolled = _load(LIVE_SCROLLED, ocr)

    _, controller = _discovery_device(scrolled)
    without_top_proof = collect_roster(
        controller,
        _DiscoveryCapture((scrolled, scrolled)),
        CATALOGUE,
        scrolled,
    )

    assert 'Search for what you love' not in without_top_proof.titles
    assert 'Browse this page for 15s to earn' not in without_top_proof.titles
    assert 'Daily quiz challenge' in without_top_proof.titles

    device, controller = _discovery_device(scrolled)
    full = discover_roster(
        controller,
        _DiscoveryCapture((scrolled, top, top, scrolled, scrolled, top, top)),
        CORPUS,
        CATALOGUE,
        scroll=True,
    )

    assert device.swipes
    assert 'Search for what you love' in full.titles
    assert 'Browse this page for 15s to earn' in full.titles
    assert 'Coupons & shopping credits for you!' in full.titles
    assert 'Daily quiz challenge' in full.titles

    search = next(entry for entry in full.entries if entry.title == 'Search for what you love')
    assert search.allowed
    assert search.key == 'search_for_what_you_love'
    assert search.category is TaskCategory.BROWSE
    assert search.dispatchable
    assert DispatchGate(CATALOGUE).authorize(search).authorized


def test_a_tapped_sheet_reopening_at_a_remembered_scroll_still_restores_the_top(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ocr = RapidOcrEngine()
    top = _load(LIVE_TOP, ocr)
    scrolled = _load(LIVE_SCROLLED, ocr)
    device, controller = _discovery_device(scrolled)
    opened = BoostList(
        snapshot=scrolled,
        route=DiscoveryRoute.BOOST,
        detail='test: Earn more reopened the sheet at its remembered scroll position',
        tap=TapRecord(
            index=1,
            label='Earn more',
            reason='test',
            requested=(1000, 900),
            clamped=(1000, 900),
            jitter=(0, 0),
            point=(1000, 900),
            suppressed=False,
        ),
    )
    monkeypatch.setattr(discovery_module, 'open_boost_list', lambda *args, **kwargs: opened)
    navigations: list[SurfaceRoute] = []

    full = discover_roster(
        controller,
        _DiscoveryCapture((scrolled, top, top, scrolled, scrolled, top, top)),
        CORPUS,
        CATALOGUE,
        navigate=lambda route: navigations.append(route),
        scroll=True,
    )

    assert navigations == [SurfaceRoute.SHORTCUT]
    assert device.swipes
    assert full.scroll_start_unconfirmed is False
    assert 'Search for what you love' in full.titles
    assert 'Browse this page for 15s to earn' in full.titles


def test_a_bottom_edge_title_only_search_row_is_reported_unread() -> None:
    frame = _snapshot(
        _box('Earn more coins', 100, 100, 500, 150),
        _box('Place an order on this page', 100, 500, 700, 540),
        _box('GO', 980, 520, 1040, 560),
        _box('Search for what you love', 100, 1880, 700, 1920),
    )

    roster = enumerate_roster(frame, CATALOGUE, route=DiscoveryRoute.BOOST)

    assert 'Search for what you love' not in roster.titles
    assert roster.card_structure_titles == ('Search for what you love',)
    assert roster.enumeration_complete is False
    assert roster.incomplete is True
    assert roster.warning is not None
    assert "'Search for what you love' had no readable card structure" in roster.warning


def test_a_read_that_cannot_prove_its_top_is_not_a_complete_enumeration() -> None:
    ocr = RapidOcrEngine()
    scrolled = _load(LIVE_SCROLLED, ocr)
    _, controller = _discovery_device(scrolled)

    # Every upward capture still differs and every downward capture is stable:
    # the restore spends its bound without proving the top.
    changed = tuple(
        Snapshot(
            image=Image.new('RGB', (scrolled.image.width, scrolled.image.height), colour),
            boxes=scrolled.boxes,
            captured_at=scrolled.captured_at,
            geometry=scrolled.geometry,
        )
        for colour in ('black', 'white', 'grey', 'black', 'white')
    )
    roster = collect_roster(
        controller,
        _DiscoveryCapture(changed),
        CATALOGUE,
        scrolled,
        max_scrolls=1,
        start_at_top=True,
    )

    assert roster.scroll_start_unconfirmed is True
    assert roster.enumeration_complete is False
    assert roster.incomplete is True
    assert roster.warning is not None
    assert 'did not prove it was at the top' in roster.warning
    assert roster.as_dict()['scroll_start_unconfirmed'] is True
