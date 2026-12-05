"""Issue #218: a task wait notices when its page has been replaced.

The recorded night lost two tasks to the same class: the executor kept acting on
a page that was no longer the task surface. These tests replay the two shapes
without a device:

* ``browse_wait`` opened ``Recently viewed`` (frame 007) and then the app showed
  the home feed (frame 009). The wait must stop on its own, record
  ``surface_lost``, return to the coins page and never poll the foreign frame to
  the catalogue deadline.
* ``surprise_items`` ran out of unopened tiles. That is ``grid_exhausted``, not a
  stalled counter, and the round must spend a bounded number of scrolls/time.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import pytest
from PIL import Image

from aliexpress_coins.control.popups import PopupCorpus, load_popup_corpus
from aliexpress_coins.perception.geometry import DeviceGeometry
from aliexpress_coins.perception.snapshot import Snapshot, TextBox
from aliexpress_coins.tasks.browse import (
    BrowseOutcome,
    ChipStatus,
    _destination_surface,
    run_browse_task,
    wait_for_timer_chip,
)
from aliexpress_coins.tasks.catalogue import TaskCatalogue, load_task_catalogue
from aliexpress_coins.tasks.discovery import RosterEntry, enumerate_roster
from aliexpress_coins.tasks.dispatch import DispatchGate
from aliexpress_coins.tasks.surprise import (
    MAX_SCROLLS,
    SURPRISE_TITLE,
    SurpriseOutcome,
    SurpriseResult,
    run_surprise_task,
)
from tests import test_tasks_browse as browse_tests
from tests import test_tasks_surprise as surprise_tests

ROOT = Path(__file__).resolve().parents[1]
CATALOGUE_PATH = ROOT / 'specs' / 'tasks.yaml'
CORPUS_PATH = ROOT / 'specs' / 'popups.yaml'
REGION = (1200, 2000)


@pytest.fixture(scope='module')
def catalogue() -> TaskCatalogue:
    return load_task_catalogue(CATALOGUE_PATH)


@pytest.fixture(scope='module')
def corpus() -> PopupCorpus:
    return load_popup_corpus(CORPUS_PATH)


def _box(text: str, left: float, top: float, right: float, bottom: float) -> TextBox:
    return TextBox(
        text=text,
        box=((left, top), (right, top), (right, bottom), (left, bottom)),
        score=0.99,
    )


def _snapshot(*boxes: TextBox) -> Snapshot:
    return Snapshot(
        image=Image.new('RGB', REGION, 'white'),
        boxes=boxes,
        captured_at=browse_tests.CAPTURED_AT,
        geometry=DeviceGeometry.from_frame(*REGION, density=240, sdk=35),
    )


# --- browse_wait: the destination is replaced by the home feed ----------------


def _recently_viewed_boost() -> Snapshot:
    return _snapshot(
        _box('Coins boost', 80, 90, 400, 150),
        _box('Browse recently viewed items', 60, 420, 700, 470),
        _box('Coins deal on viewed, in-cart items', 60, 480, 700, 530),
        _box('GO', 1000, 480, 1080, 530),
        _box('Place an order on this page', 60, 1000, 500, 1050),
        _box('GO', 1000, 1050, 1080, 1100),
    )


def _recently_viewed_destination(*, chip: str | None = '12s') -> Snapshot:
    boxes = [
        _box('Recently viewed', 60, 100, 600, 160),
        _box('Stack Coins, Save More!', 60, 170, 700, 220),
        _box('History', 60, 280, 200, 320),
        _box('Cart', 220, 280, 340, 320),
        _box('Wireless CarPlay Interface', 60, 500, 560, 550),
        _box('C$197.64', 60, 560, 300, 610),
        _box("Miyota 9015 Men's Watch", 620, 500, 1100, 550),
        _box('C$566.75', 620, 560, 860, 610),
    ]
    if chip is not None:
        boxes.append(_box(chip, 1100, 1000, 1160, 1040))
    return _snapshot(*boxes)


def _home_feed() -> Snapshot:
    return _snapshot(
        _box('AliExpress', 60, 100, 400, 160),
        _box('Explore', 60, 200, 300, 250),
        _box('New Shoppers', 60, 900, 500, 960),
        _box('Bundle deals', 60, 1100, 500, 1160),
        _box('Free items', 60, 1400, 500, 1460),
        _box('Home', 100, 1860, 200, 1900),
        _box('Shop', 320, 1860, 420, 1900),
        _box('BUY', 560, 1860, 640, 1900),
        _box('Cart', 760, 1860, 860, 1900),
        _box('Account', 960, 1860, 1080, 1900),
    )


def _recently_viewed_entry(catalogue: TaskCatalogue) -> RosterEntry:
    roster = enumerate_roster(_recently_viewed_boost(), catalogue)
    for entry in roster.entries:
        if entry.key == 'recently_viewed':
            return DispatchGate(catalogue).authorize(entry)
    raise AssertionError('recently_viewed is not in the synthetic roster')


def test_recently_viewed_stops_with_surface_lost_when_the_home_feed_replaces_it(
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
    tmp_path: Path,
) -> None:
    destination = _recently_viewed_destination()
    home = _home_feed()
    coins = browse_tests._coin_frame()
    # The popup sweep and arrival read the first destination frames; the chip
    # poll then sees the page replaced. A later timeout would consume ~40 polls.
    capture = browse_tests._QueueCapture([destination, destination, home, home, home, home, coins, coins])
    world = browse_tests._World(
        series={
            'boost': (_recently_viewed_boost(),),
            'destination': (destination,),
            'coins': (coins,),
        },
        transitions={('boost', 'go'): 'destination'},
    )
    clock = browse_tests._SteppingClock(step=0.5)

    result = run_browse_task(
        browse_tests._controller(world, world.frame),
        capture,
        corpus,
        browse_tests._state(tmp_path),
        _recently_viewed_entry(catalogue),
        snapshot=world.frame,
        navigate=world.navigate,
        load_timeout=1.0,
        arrival_timeout=1.0,
        chip_interval=0.5,
        return_timeout=2.0,
        return_interval=0.5,
        clock=clock,
        sleep=clock.sleep,
    )

    assert result.outcome is BrowseOutcome.FAILED
    assert result.verification == 'surface_lost'
    assert result.returned is True
    assert "'Recently viewed' list" in result.detail
    assert 'home feed' in result.detail
    assert 'consecutive frame(s)' in result.detail
    assert result.chip is not None
    assert result.chip.status is not None
    assert result.chip.missed_surfaces >= 3
    # The wait stopped on the replaced page, not at the 20 s catalogue bound.
    assert capture.calls < 15


def test_the_destination_predicate_names_the_home_feed_as_foreign() -> None:
    from aliexpress_coins.tasks.browse import _destination_surface, _surface_name
    from aliexpress_coins.tasks.surface import is_home_feed, is_non_app_surface, is_recently_viewed_list

    destination = _recently_viewed_destination()
    home = _home_feed()
    launcher = _snapshot(
        _box('3:36', 20, 5, 100, 35),
        _box('日', 500, 700, 560, 760),
        _box('24', 580, 700, 640, 760),
    )

    assert is_recently_viewed_list(destination) is True
    # A boost page can repeat the row's own title; it is not the destination.
    assert is_recently_viewed_list(_recently_viewed_boost()) is False
    assert is_home_feed(home) is True
    assert is_non_app_surface(launcher) is True
    assert _surface_name(home) == 'home feed'
    assert _surface_name(destination) == 'Recently viewed list'
    on_destination = _destination_surface()
    assert on_destination(destination) is True
    assert on_destination(home) is False
    # A launcher is not a replaced task page: the existing foreground-loss path
    # must still read it and record the diagnostic frame.
    assert on_destination(launcher) is True


def test_expected_surface_names_cover_the_catalogued_browse_families() -> None:
    from aliexpress_coins.tasks.browse import _expected_surface_name, _surface_name

    catalogue = load_task_catalogue(CATALOGUE_PATH)
    specs = {spec.key: spec for spec in catalogue.allowed}
    assert 'Recently viewed' in _expected_surface_name(specs['recently_viewed'])
    assert 'coin store' in _expected_surface_name(specs['sponsored_items'])
    assert 'event landing' in _expected_surface_name(specs['shopping_credits_checkin'])
    assert 'super_discounts' in _expected_surface_name(specs['super_discounts'])
    assert _surface_name(_snapshot(_box('Use coins for discounts', 60, 100, 700, 160))) == 'coin store'
    event = _snapshot(
        _box('World Tour Go', 60, 100, 500, 160),
        _box('Sorry, this event is currently invite-only. Keep an eye out for invites!', 60, 300, 1100, 360),
        _box('Play more', 500, 1700, 700, 1760),
    )
    assert _surface_name(event) == 'event landing'


def test_surface_lost_after_must_be_positive() -> None:
    with pytest.raises(ValueError, match='surface_lost_after'):
        wait_for_timer_chip(
            browse_tests._QueueCapture([_recently_viewed_destination()]),
            timeout=1.0,
            surface=_destination_surface(),
            surface_lost_after=0,
        )


def test_surface_aware_chip_wait_clears_on_the_same_destination() -> None:
    clock = browse_tests._SteppingClock(step=0.5)
    capture = browse_tests._QueueCapture(
        [_recently_viewed_destination(chip='6s'), _recently_viewed_destination(chip=None)]
    )

    wait = wait_for_timer_chip(
        capture,
        timeout=20.0,
        interval=0.5,
        initial=_recently_viewed_destination(chip='12s'),
        surface=_destination_surface(),
        clock=clock,
        sleep=clock.sleep,
    )

    assert wait.status is ChipStatus.CLEARED
    assert wait.seen is True
    assert wait.missed_surfaces == 0


def test_surface_aware_chip_wait_reads_the_cleared_check_after_a_running_chip() -> None:
    clock = browse_tests._SteppingClock(step=0.5)
    capture = browse_tests._QueueCapture([_recently_viewed_destination(chip='✓')])

    wait = wait_for_timer_chip(
        capture,
        timeout=20.0,
        interval=0.5,
        initial=_recently_viewed_destination(chip='6s'),
        surface=_destination_surface(),
        clock=clock,
        sleep=clock.sleep,
    )

    assert wait.status is ChipStatus.CLEARED
    assert wait.seen is True
    assert wait.final is not None
    assert wait.final.checked is True


def test_surface_aware_chip_wait_absent_and_already_clear() -> None:
    clock = browse_tests._SteppingClock(step=0.5)
    absent = wait_for_timer_chip(
        browse_tests._QueueCapture([_recently_viewed_destination(chip=None)]),
        timeout=20.0,
        interval=0.5,
        initial=_recently_viewed_destination(chip=None),
        surface=_destination_surface(),
        clock=clock,
        sleep=clock.sleep,
    )
    assert absent.status is ChipStatus.ABSENT

    already = wait_for_timer_chip(
        browse_tests._QueueCapture([_recently_viewed_destination(chip='✓')]),
        timeout=20.0,
        interval=0.5,
        initial=_recently_viewed_destination(chip='✓'),
        surface=_destination_surface(),
        clock=clock,
        sleep=clock.sleep,
    )
    assert already.status is ChipStatus.ALREADY_CLEAR


def test_surface_aware_chip_wait_times_out_while_the_destination_stays() -> None:
    clock = browse_tests._SteppingClock(step=1.0)

    wait = wait_for_timer_chip(
        browse_tests._QueueCapture([_recently_viewed_destination(chip='9s')]),
        timeout=2.0,
        interval=1.0,
        initial=_recently_viewed_destination(chip='9s'),
        surface=_destination_surface(),
        clock=clock,
        sleep=clock.sleep,
    )

    assert wait.status is ChipStatus.TIMED_OUT
    assert wait.seen is True


# --- surprise_items: an exhausted grid is not a stalled counter ---------------


def test_surprise_round_timeout_must_be_positive(
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
    tmp_path: Path,
) -> None:
    with pytest.raises(ValueError, match='round_timeout'):
        _run_surprise(
            _inert_world(),
            catalogue,
            corpus,
            surprise_tests._state(tmp_path),
            max_rounds=1,
            round_timeout=0.0,
        )


def _partial_grid(counter: int, products: Sequence[str]) -> Snapshot:
    boxes = [
        _box(SURPRISE_TITLE, 270, 200, 930, 270),
        _box('Tap 3 items on this page to earn coins', 253, 332, 946, 384),
        _box('+1', 345, 447, 395, 482),
        _box(f'{counter}/3', 480, 440, 573, 490),
    ]
    for index, product in enumerate(products):
        column = index % 2
        row = index // 2
        left = 90.0 if column == 0 else 690.0
        top = 600.0 + 300.0 * row
        boxes.append(_box(product, left, top, left + 400, top + 55))
    return _snapshot(*boxes)


def _inert_world() -> surprise_tests._World:
    """Every product opens a detail and returns to the same uncredited grid.

    The grid carries two product cards, so the executor can exhaust every
    unopened tile without reaching the separate product-page retreat cap. That
    is the case that must be ``grid_exhausted`` rather than ``counter_stalled``.
    """
    pending: dict[str, str] = {}

    def on_tap(screen: str, label: str | None, _count: int) -> str | None:
        if screen == 'grid' and label in surprise_tests.PRODUCTS[:2]:
            pending['return'] = 'grid'
            return 'detail'
        return None

    def on_key(screen: str, key: str, _count: int) -> str | None:
        if screen == 'detail' and key == 'KEYCODE_BACK':
            return pending.pop('return')
        return None

    return surprise_tests._World(
        series={
            'boost': (surprise_tests._boost_frame(progress='1/2'),),
            'grid': (_partial_grid(0, surprise_tests.PRODUCTS[:2]),),
            'detail': (surprise_tests._detail_frame(),),
            'coins': (surprise_tests._coins_frame(),),
        },
        transitions={('boost', 'GO'): 'grid'},
        on_tap=on_tap,
        on_key=on_key,
    )


def _run_surprise(
    world: surprise_tests._World,
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
    state: object,
    *,
    entry: RosterEntry | None = None,
    **kwargs: object,
) -> SurpriseResult:
    clock = surprise_tests._SteppingClock(step=0.5)
    options: dict[str, object] = {
        'navigate': world.navigate,
        'arrival_timeout': 1.0,
        'exit_timeout': 1.0,
        'counter_timeout': 0.5,
        'tile_timeout': 0.5,
        'return_timeout': 2.0,
        'return_interval': 0.5,
        'clock': clock,
        'sleep': clock.sleep,
    }
    options.update(kwargs)
    return run_surprise_task(
        surprise_tests._controller(world, world.frame),
        world.capture,
        corpus,
        state,  # type: ignore[arg-type]
        entry if entry is not None else surprise_tests._entry(catalogue, progress='1/2'),
        **options,  # type: ignore[arg-type]
    )


def test_surprise_items_reports_grid_exhausted_not_counter_stalled(
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
    tmp_path: Path,
) -> None:
    result = _run_surprise(
        _inert_world(),
        catalogue,
        corpus,
        surprise_tests._state(tmp_path),
        max_rounds=1,
        round_timeout=1000.0,
    )

    assert result.outcome is SurpriseOutcome.FAILED
    assert result.verification == 'grid_exhausted'
    assert result.round_records[0].failure == 'grid_exhausted'
    assert result.round_records[0].counter_unit == 'page_taps'
    scrolls = result.round_records[0].scrolls
    assert 0 < scrolls <= MAX_SCROLLS
    assert 'no openable product tile remained' in result.detail
    assert f'{scrolls} scroll(s)' in result.detail
    assert 'page tap counter' in result.detail
    assert 'the roster row counts rounds, not page taps' in result.detail


def _advanced_then_exhausted_world() -> surprise_tests._World:
    """Round 1 credits A/B/C; round 2 starts at 1/3 with only those tiles left."""
    pending: dict[str, str] = {}

    def on_tap(screen: str, label: str | None, _count: int) -> str | None:
        if screen == 'r1grid0' and label == 'Product A':
            pending['return'] = 'r1grid1'
            return 'detail'
        if screen == 'r1grid1' and label == 'Product B':
            pending['return'] = 'r1grid2'
            return 'detail'
        if screen == 'r1grid2' and label == 'Product C':
            pending['return'] = 'r1grid3'
            return 'detail'
        if screen == 'r1grid3' and label == 'Next round':
            return 'r2grid0'
        if screen == 'r2grid0' and label in {'Product A', 'Product B'}:
            pending['return'] = 'r2grid0'
            return 'detail'
        return None

    def on_key(screen: str, key: str, _count: int) -> str | None:
        if screen == 'detail' and key == 'KEYCODE_BACK':
            return pending.pop('return')
        return None

    return surprise_tests._World(
        series={
            'boost': (surprise_tests._boost_frame(progress='0/2'),),
            'r1grid0': (surprise_tests._grid_frame(0),),
            'r1grid1': (surprise_tests._grid_frame(1),),
            'r1grid2': (surprise_tests._grid_frame(2),),
            'r1grid3': (surprise_tests._grid_frame(3, next_round=True),),
            'r2grid0': (_partial_grid(1, surprise_tests.PRODUCTS[:3]),),
            'detail': (surprise_tests._detail_frame(),),
            'coins': (surprise_tests._coins_frame(),),
        },
        transitions={('boost', 'GO'): 'r1grid0'},
        on_tap=on_tap,
        on_key=on_key,
    )


def test_counter_advanced_but_no_unopened_tile_is_still_grid_exhausted(
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
    tmp_path: Path,
) -> None:
    result = _run_surprise(
        _advanced_then_exhausted_world(),
        catalogue,
        corpus,
        surprise_tests._state(tmp_path),
        entry=surprise_tests._entry(catalogue, progress='0/2'),
        max_rounds=2,
        round_timeout=1000.0,
    )

    # Round 1 paid and is recorded; round 2 cannot open another tile. The
    # second record must name the exhausted grid, not a stalled counter.
    assert result.outcome is SurpriseOutcome.COMPLETED
    second = result.round_records[1]
    assert second.failure == 'grid_exhausted'
    assert second.counter_before == 1
    assert second.counter_after == 1
    assert '1/3' in second.detail
    assert 'page tap counter' in second.detail


# --- a round that keeps finding fresh tiles still has a time bound ------------


def _fresh_grid(index: int) -> Snapshot:
    return _partial_grid(0, (f'Fresh {index} A', f'Fresh {index} B'))


def _ever_fresh_world(count: int = 40) -> surprise_tests._World:
    pending: dict[str, str] = {}

    def on_tap(screen: str, label: str | None, _count: int) -> str | None:
        if screen.startswith('g') and label is not None and label.startswith('Fresh'):
            pending['return'] = f'g{int(screen[1:]) + 1}'
            return 'detail'
        return None

    def on_key(screen: str, key: str, _count: int) -> str | None:
        if screen == 'detail' and key == 'KEYCODE_BACK':
            return pending.pop('return')
        return None

    series: dict[str, Sequence[Snapshot]] = {
        'boost': (surprise_tests._boost_frame(progress='1/2'),),
        **{f'g{index}': (_fresh_grid(index),) for index in range(count)},
        'detail': (surprise_tests._detail_frame(),),
        'coins': (surprise_tests._coins_frame(),),
    }
    return surprise_tests._World(
        series=series,
        transitions={('boost', 'GO'): 'g0'},
        on_tap=on_tap,
        on_key=on_key,
    )


def test_a_round_that_keeps_finding_tiles_still_stops_at_its_time_budget(
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
    tmp_path: Path,
) -> None:
    clock = surprise_tests._SteppingClock(step=1.0)
    world = _ever_fresh_world()
    result = run_surprise_task(
        surprise_tests._controller(world, world.frame),
        world.capture,
        corpus,
        surprise_tests._state(tmp_path),
        surprise_tests._entry(catalogue, progress='1/2'),
        navigate=world.navigate,
        arrival_timeout=1.0,
        exit_timeout=1.0,
        counter_timeout=0.5,
        tile_timeout=0.5,
        round_timeout=5.0,
        return_timeout=2.0,
        return_interval=0.5,
        max_rounds=1,
        clock=clock,
        sleep=clock.sleep,
    )

    assert result.outcome is SurpriseOutcome.FAILED
    assert result.verification == 'round_budget'
    record = result.round_records[0]
    assert record.failure == 'round_budget'
    assert record.taps <= 2
    assert 'round budget' in result.detail
    assert 'page tap counter' in result.detail
    assert clock.value >= 5.0
