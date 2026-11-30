"""Issue #187: a lost surprise grid is recovered, not turned into an abort.

The recorded run ``20261130T132932Z`` tapped a tile, followed the app's own
navigation into the general product feed (``frame-014``), and then reached a real
product page (``frame-016``) whose ``Buy now`` control aborted the whole night.
A product page is a legitimate destination of this task: the executor must leave
it with BACK and the guard must withhold the purchase controls. The feed, which
has card titles and prices but neither the surprise header nor the counter, is a
lost surface and is re-entered through the measured route.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest
from PIL import Image

from aliexpress_coins.perception.geometry import DeviceGeometry
from aliexpress_coins.perception.snapshot import Snapshot, TextBox
from aliexpress_coins.runner.report import RunReport, RunStatus
from aliexpress_coins.runner.safety import AbortCode, RunAborted, SafetyGuard, find_dangerous_controls
from aliexpress_coins.tasks.catalogue import TaskCatalogue, load_task_catalogue
from aliexpress_coins.tasks.surface import SurfaceRoute
from aliexpress_coins.tasks.surprise import (
    MAX_LOST_GRID_RECOVERIES,
    SURPRISE_TITLE,
    SurpriseOutcome,
    _confirm_surprise_grid,
    _is_lost_card_surface,
    _read_counter_after_dwell,
    _recover_lost_grid,
    is_surprise_grid,
)
from tests.test_tasks_surprise import (
    CATALOGUE_PATH,
    DATA,
    PRODUCTS,
    _boost_frame,
    _box,
    _coins_frame,
    _detail_frame,
    _grid_frame,
    _run,
    _snapshot,
    _state,
    _World,
)

CAPTURED_AT = datetime(2026, 11, 30, 13, 29, tzinfo=UTC)
FEED_EVIDENCE = DATA / 'flows' / 'surprise_items_issue_187_product_feed.json'


@pytest.fixture(scope='module')
def catalogue() -> TaskCatalogue:
    return load_task_catalogue(CATALOGUE_PATH)


def _payload() -> dict[str, Any]:
    payload: dict[str, Any] = json.loads(FEED_EVIDENCE.read_text(encoding='utf-8'))
    return payload


def _feed_frame() -> Snapshot:
    """Replay frame-014's OCR shape: a two-column feed with no task markers."""
    frame = _payload()['frame']
    boxes = tuple(
        TextBox(
            text=item['text'],
            box=(
                (item['box'][0], item['box'][1]),
                (item['box'][2], item['box'][1]),
                (item['box'][2], item['box'][3]),
                (item['box'][0], item['box'][3]),
            ),
            score=item['score'],
        )
        for item in frame['boxes']
    )
    width, height = frame['width'], frame['height']
    return Snapshot(
        image=Image.new('RGB', (width, height), 'white'),
        boxes=boxes,
        captured_at=CAPTURED_AT,
        geometry=DeviceGeometry.from_frame(width, height, density=240, sdk=35),
    )


def _feed_with_buy_now() -> Snapshot:
    """The frame-014 card feed carrying a real ``Buy now`` caption."""
    feed = _feed_frame()
    return _snapshot(*feed.boxes, _box('Buy now', 895, 1859, 988, 1890))


def _product_page_without_item_counter() -> Snapshot:
    """Frame-016's shape: real sticky-bar controls but no ``Item N/n`` line."""
    return _snapshot(
        _box('C$11.35', 60, 300, 300, 350),
        _box('One-time offer, act fast', 60, 400, 700, 450),
        _box('Add to cart', 393, 1860, 510, 1887),
        _box('Buy now', 895, 1859, 988, 1890),
    )


def _feed_drift_world(
    feed: Snapshot,
    *,
    detail: Snapshot | None = None,
    first_return: str = 'feed',
) -> _World:
    """Product A returns to the feed; the measured route recovers grid1."""
    pending: dict[str, str] = {}
    next_grid = {'grid0': 'grid1', 'grid1': 'grid2', 'grid2': 'grid3'}

    def on_tap(screen: str, label: str | None, _count: int) -> str | None:
        if screen in next_grid and label in PRODUCTS[:3]:
            pending['return'] = first_return if screen == 'grid0' else next_grid[screen]
            pending['grid'] = next_grid[screen]
            return 'detail'
        if screen == 'coins' and label == 'Earn more >':
            return 'boost_route'
        if screen == 'boost_route' and label == 'GO':
            return pending.pop('grid')
        if screen == 'grid3' and label == 'Mission Completed':
            return 'complete'
        return None

    def on_key(screen: str, key: str, _count: int) -> str | None:
        if screen == 'detail' and key == 'KEYCODE_BACK':
            return pending.pop('return')
        return None

    return _World(
        series={
            'boost': (_boost_frame(progress='1/2'),),
            'grid0': (_grid_frame(0),),
            'grid1': (_grid_frame(1),),
            'grid2': (_grid_frame(2),),
            'grid3': (_grid_frame(3, mission=True),),
            'complete': (_grid_frame(3),),
            'detail': (detail if detail is not None else _detail_frame(),),
            'feed': (feed,),
            'coins': (_coins_frame(),),
            'boost_route': (_boost_frame(progress='1/2'),),
        },
        transitions={('boost', 'GO'): 'grid0'},
        on_tap=on_tap,
        on_key=on_key,
    )


def test_frame_014_is_not_a_surprise_grid() -> None:
    feed = _feed_frame()

    assert is_surprise_grid(feed) is False
    assert not any('Browse surprise items' in box.text for box in feed.boxes)
    assert not any('/3' in box.text for box in feed.boxes)


def test_drifting_into_the_product_feed_is_recovered_and_the_round_completes(
    catalogue: TaskCatalogue,
    tmp_path: Path,
) -> None:
    from aliexpress_coins.control.popups import load_popup_corpus

    corpus = load_popup_corpus(Path('specs/popups.yaml'))
    feed = _feed_frame()
    world = _feed_drift_world(feed)

    result = _run(
        world,
        catalogue,
        corpus,
        _state(tmp_path),
        max_rounds=1,
        arrival_timeout=0.2,
        exit_timeout=0.2,
        counter_timeout=0.1,
    )

    assert result.outcome is SurpriseOutcome.COMPLETED
    assert result.verification == 'counter_complete'
    assert result.round_records[0].counter_change == '0/3 -> 3/3'
    assert result.product_page_retreats == 3
    assert result.lost_surface_recoveries == 1
    assert result.lost_surface_recoveries <= 2
    assert 'retreated from 3 product page(s)' in result.detail
    assert 'spent 1 measured-route re-entry attempt(s) on a lost grid surface' in result.detail

    product_taps = [tap.label for tap in result.taps if tap.label in PRODUCTS]
    assert product_taps == ['Product A', 'Product B', 'Product C']
    # No feed recommendation was ever tapped: the drift was repaired first.
    feed_labels = {item['text'] for item in _payload()['frame']['boxes']}
    assert not any(tap.label in feed_labels for tap in result.taps)
    assert any(tap.label == 'Earn more' for tap in result.taps)

    payload = result.as_dict()
    assert payload['product_page_retreats'] == 3
    assert payload['retreats'] == 3
    assert payload['lost_surface_recoveries'] == 1
    assert payload['outcome'] == 'completed'


def _immediate_feed_world(feed: Snapshot, *, reachable: bool = True) -> _World:
    """A tile tap lands on the feed before any product page is shown."""
    pending: dict[str, str] = {}
    next_grid = {'grid0': 'grid1', 'grid1': 'grid2', 'grid2': 'grid3'}

    def on_tap(screen: str, label: str | None, _count: int) -> str | None:
        if screen == 'grid0' and label == 'Product A':
            pending['grid'] = 'grid1'
            return 'feed'
        if screen in ('grid1', 'grid2') and label in PRODUCTS[:3]:
            pending['return'] = next_grid[screen]
            return 'detail'
        if screen == 'coins' and label == 'Earn more >':
            return 'boost_route' if reachable else None
        if screen == 'boost_route' and label == 'GO':
            return pending.pop('grid')
        if screen == 'grid3' and label == 'Mission Completed':
            return 'complete'
        return None

    def on_key(screen: str, key: str, _count: int) -> str | None:
        if screen == 'detail' and key == 'KEYCODE_BACK':
            return pending.pop('return')
        return None

    series: dict[str, Sequence[Snapshot]] = {
        'boost': (_boost_frame(progress='1/2'),),
        'grid0': (_grid_frame(0),),
        'grid1': (_grid_frame(1),),
        'grid2': (_grid_frame(2),),
        'grid3': (_grid_frame(3, mission=True),),
        'complete': (_grid_frame(3),),
        'detail': (_detail_frame(),),
        'feed': (feed,),
        'coins': (_coins_frame(),),
    }
    if reachable:
        series['boost_route'] = (_boost_frame(progress='1/2'),)
    return _World(series=series, transitions={('boost', 'GO'): 'grid0'}, on_tap=on_tap, on_key=on_key)


def test_a_tile_that_lands_directly_on_the_feed_is_recovered_before_another_tap(
    catalogue: TaskCatalogue,
    tmp_path: Path,
) -> None:
    from aliexpress_coins.control.popups import load_popup_corpus

    corpus = load_popup_corpus(Path('specs/popups.yaml'))
    result = _run(
        _immediate_feed_world(_feed_frame()),
        catalogue,
        corpus,
        _state(tmp_path),
        max_rounds=1,
        arrival_timeout=0.2,
        exit_timeout=0.2,
        counter_timeout=0.1,
    )

    assert result.outcome is SurpriseOutcome.COMPLETED
    assert result.round_records[0].counter_change == '0/3 -> 3/3'
    assert result.lost_surface_recoveries == 1
    # Product A never reached a detail page, so only B and C are retreats.
    assert result.product_page_retreats == 2
    assert not any(tap.label in {'Wireless Earbuds Pro', 'Smart Watch Band'} for tap in result.taps)


def test_a_feed_that_the_route_cannot_restore_fails_honestly(
    catalogue: TaskCatalogue,
    tmp_path: Path,
) -> None:
    from aliexpress_coins.control.popups import load_popup_corpus

    corpus = load_popup_corpus(Path('specs/popups.yaml'))
    result = _run(
        _immediate_feed_world(_feed_frame(), reachable=False),
        catalogue,
        corpus,
        _state(tmp_path),
        max_rounds=1,
        arrival_timeout=0.2,
        exit_timeout=0.2,
        counter_timeout=0.1,
    )

    assert result.outcome is SurpriseOutcome.FAILED
    assert result.verification == 'grid_disappeared'
    assert 'could not re-enter it' in result.detail
    assert 'spent 1 measured-route re-entry attempt(s) on a lost grid surface' in result.detail
    assert 'recovered' not in result.detail
    assert result.lost_surface_recoveries == 1
    assert result.recorded is False


def test_a_feed_appearing_while_the_counter_is_read_is_recovered_before_the_next_tap(
    catalogue: TaskCatalogue,
    tmp_path: Path,
) -> None:
    from aliexpress_coins.control.popups import load_popup_corpus

    corpus = load_popup_corpus(Path('specs/popups.yaml'))
    feed = _feed_frame()
    pending: dict[str, str] = {}

    def on_tap(screen: str, label: str | None, _count: int) -> str | None:
        if screen == 'grid0' and label == 'Product A':
            pending['return'] = 'grid1'
            pending['grid'] = 'grid1'
            return 'detail'
        if screen == 'grid1' and label == 'Product B':
            pending['return'] = 'grid2'
            return 'detail'
        if screen == 'grid2' and label == 'Product C':
            pending['return'] = 'grid3'
            return 'detail'
        if screen == 'coins' and label == 'Earn more >':
            return 'boost_route'
        if screen == 'boost_route' and label == 'GO':
            return pending.pop('grid')
        if screen == 'grid3' and label == 'Mission Completed':
            return 'complete'
        return None

    def on_key(screen: str, key: str, _count: int) -> str | None:
        if screen == 'detail' and key == 'KEYCODE_BACK':
            target = pending.pop('return')
            if target == 'grid1':
                pending['grid'] = 'grid1'
            return target
        return None

    world = _World(
        series={
            'boost': (_boost_frame(progress='1/2'),),
            'grid0': (_grid_frame(0),),
            'grid1': (_grid_frame(1), feed),
            'grid2': (_grid_frame(2),),
            'grid3': (_grid_frame(3, mission=True),),
            'complete': (_grid_frame(3),),
            'detail': (_detail_frame(),),
            'feed': (feed,),
            'coins': (_coins_frame(),),
            'boost_route': (_boost_frame(progress='1/2'),),
        },
        transitions={('boost', 'GO'): 'grid0'},
        on_tap=on_tap,
        on_key=on_key,
    )

    result = _run(
        world,
        catalogue,
        corpus,
        _state(tmp_path),
        max_rounds=1,
        arrival_timeout=0.2,
        exit_timeout=0.2,
        counter_timeout=5.0,
    )

    assert result.outcome is SurpriseOutcome.COMPLETED
    assert result.round_records[0].counter_change == '0/3 -> 3/3'
    assert result.lost_surface_recoveries == 1
    assert [tap.label for tap in result.taps if tap.label in PRODUCTS] == ['Product A', 'Product B', 'Product C']


def test_a_product_page_with_real_purchase_controls_is_retreated_from_not_aborted(
    catalogue: TaskCatalogue,
) -> None:
    page = _product_page_without_item_counter()
    guard = SafetyGuard(catalogue=catalogue)

    # Both sticky-bar controls are present, so the page is a product detail
    # even without the ``Item N/n`` line. Those two captions are withheld.
    assert find_dangerous_controls(page, task_key='surprise_items') == ()
    with guard.task(SURPRISE_TITLE, key='surprise_items'):
        guard.inspect(page)
        guard.inspect(page)
        guard.inspect(page)

    assert guard.streak == 0
    assert guard.task_running is False


def test_a_purchase_control_on_the_grid_still_aborts(catalogue: TaskCatalogue) -> None:
    grid = _snapshot(
        _box(SURPRISE_TITLE, 270, 200, 930, 270),
        _box('Tap 3 items on this page to earn coins', 253, 332, 946, 384),
        _box('0/3', 480, 440, 573, 490),
        _box('Add to cart', 393, 1860, 510, 1887),
        _box('Buy now', 895, 1859, 988, 1890),
    )
    guard = SafetyGuard(catalogue=catalogue)

    assert [box.text for box in find_dangerous_controls(grid, task_key='surprise_items')] == ['Add to cart', 'Buy now']
    with pytest.raises(RunAborted) as raised, guard.task(SURPRISE_TITLE, key='surprise_items'):
        guard.inspect(grid)

    assert raised.value.code is AbortCode.DANGEROUS_CONTROL


def test_the_report_distinguishes_retreats_from_dangerous_control_aborts(tmp_path: Path) -> None:
    retreat = RunReport(tmp_path, '20261130T132932Z', budget_seconds=1200.0, started_at=CAPTURED_AT)
    retreat.record_task(
        title=SURPRISE_TITLE,
        key='surprise_items',
        category='item_tap',
        outcome='completed',
        verification='counter_complete',
        detail='1 round(s) completed; retreated from 3 product page(s), leaving purchase controls untouched',
        duration_seconds=24.0,
        completed=True,
        result={'product_page_retreats': 3, 'lost_surface_recoveries': 1},
    )
    retreat.finish(RunStatus.COMPLETED, budget_used_seconds=24.0, finished_at=CAPTURED_AT)
    retreat.write()

    abort = RunReport(tmp_path, '20261130T140000Z', budget_seconds=1200.0, started_at=CAPTURED_AT)
    abort.abort = {
        'code': 'dangerous_control',
        'reason': "a 'Buy now' control appeared while Browse surprise items was running",
        'screen': {'state': 'page', 'surface': 'surprise_grid', 'labels': ['Buy now']},
    }
    abort.finish(RunStatus.ABORTED, detail='aborted', budget_used_seconds=308.8, finished_at=CAPTURED_AT)
    abort.write()

    retreat_payload = retreat.as_dict()
    abort_payload = json.loads(abort.json_path.read_text(encoding='utf-8'))
    retreat_summary = retreat.summary_path.read_text(encoding='utf-8')
    abort_summary = abort.summary_path.read_text(encoding='utf-8')

    assert retreat_payload['safety'] == {'product_page_retreats': 3, 'dangerous_control_aborts': 0}
    assert abort_payload['safety'] == {'product_page_retreats': 0, 'dangerous_control_aborts': 1}
    assert '**Safety:** retreated from 3 product page(s) with purchase controls withheld' in retreat_summary
    assert '0 dangerous_control abort(s)' in retreat_summary
    assert 'retreated from 0 product page(s)' in abort_summary
    assert '1 dangerous_control abort(s)' in abort_summary
    assert '**Abort:** dangerous_control' in abort_summary


def test_the_lost_grid_recovery_bound_returns_a_sentence_not_a_tap() -> None:
    """The bound is spent before the route is fired, so no action is guessed."""
    recovered, stop, failure, route_fired = _recover_lost_grid(
        cast(Any, None),
        cast(Any, None),
        cast(Any, None),
        None,
        cast(Any, None),
        spec=cast(Any, None),
        row_label='',
        subtitle_patterns=(),
        templates=None,
        route=SurfaceRoute.SHORTCUT,
        arrival_timeout=0.0,
        return_timeout=0.0,
        return_interval=0.0,
        return_attempts=1,
        interval=0.0,
        settle=0.0,
        clock=lambda: 0.0,
        sleep=lambda _seconds: None,
        logger=logging.getLogger(__name__),
        taps=[],
        swipes=[],
        dismissals=[],
        lost_surfaces=MAX_LOST_GRID_RECOVERIES,
        bound_message='the bound was spent',
        stop_message='stop',
        unreachable_message='unreachable',
        reentry_detail='detail',
    )

    assert recovered is None
    assert stop is None
    assert failure == 'the bound was spent'
    assert route_fired is False


def test_a_non_card_page_is_not_counted_as_a_lost_feed() -> None:
    blank = _snapshot(_box('AliExpress', 60, 100, 400, 160))

    reading = _read_counter_after_dwell(
        cast(Any, None),
        _grid_frame(0),
        None,
        timeout=0.0,
        interval=0.0,
        clock=lambda: 0.0,
        sleep=lambda _seconds: None,
    )[1]
    assert reading is not None
    assert reading.completed == 0
    assert _is_lost_card_surface(blank) is False


def _counter_feed_without_a_route(feed: Snapshot) -> _World:
    """The counter dwell paints the feed, but the boost route cannot reopen it."""
    pending: dict[str, str] = {}

    def on_tap(screen: str, label: str | None, _count: int) -> str | None:
        if screen == 'grid0' and label == 'Product A':
            pending['return'] = 'grid1'
            return 'detail'
        return None

    def on_key(screen: str, key: str, _count: int) -> str | None:
        if screen == 'detail' and key == 'KEYCODE_BACK':
            return pending.pop('return')
        return None

    return _World(
        series={
            'boost': (_boost_frame(progress='1/2'),),
            'grid0': (_grid_frame(0),),
            'grid1': (_grid_frame(1), feed),
            'detail': (_detail_frame(),),
            'coins': (_coins_frame(),),
        },
        transitions={('boost', 'GO'): 'grid0'},
        on_tap=on_tap,
        on_key=on_key,
    )


def test_a_lost_feed_whose_route_fails_fails_the_round_not_the_night(
    catalogue: TaskCatalogue,
    tmp_path: Path,
) -> None:
    from aliexpress_coins.control.popups import load_popup_corpus

    corpus = load_popup_corpus(Path('specs/popups.yaml'))

    result = _run(
        _counter_feed_without_a_route(_feed_frame()),
        catalogue,
        corpus,
        _state(tmp_path),
        max_rounds=1,
        arrival_timeout=0.2,
        exit_timeout=0.2,
        counter_timeout=5.0,
    )

    assert result.outcome is SurpriseOutcome.FAILED
    assert result.verification == 'grid_disappeared'
    assert 'could not re-enter it' in result.detail
    assert 'spent 1 measured-route re-entry attempt(s) on a lost grid surface' in result.detail
    assert 'recovered' not in result.detail
    assert result.lost_surface_recoveries == 1


def test_back_to_a_non_card_page_is_a_misroute_not_a_feed_retreat(
    catalogue: TaskCatalogue,
    tmp_path: Path,
) -> None:
    blank = _snapshot(_box('AliExpress', 60, 100, 400, 160))
    world = _World(
        series={
            'boost': (_boost_frame(progress='1/2'),),
            'grid0': (_grid_frame(0),),
            'detail': (_detail_frame(),),
            'blank': (blank,),
            'coins': (_coins_frame(),),
        },
        transitions={('boost', 'GO'): 'grid0', ('grid0', 'Product A'): 'detail'},
        on_key=lambda screen, key, _count: 'blank' if screen == 'detail' and key == 'KEYCODE_BACK' else None,
    )

    from aliexpress_coins.control.popups import load_popup_corpus

    result = _run(
        world,
        catalogue,
        load_popup_corpus(Path('specs/popups.yaml')),
        _state(tmp_path),
        max_rounds=1,
        arrival_timeout=0.2,
        exit_timeout=0.2,
    )

    assert result.outcome is SurpriseOutcome.FAILED
    assert result.verification == 'back_not_reached'
    assert result.lost_surface_recoveries == 0
    assert result.product_page_retreats == 1


def test_a_tap_on_an_unproven_scroller_is_restored_before_another_tap(
    catalogue: TaskCatalogue,
    tmp_path: Path,
) -> None:
    scrolled = _snapshot(
        _box('Product A', 90, 300, 490, 355),
        _box('C$12.99', 90, 470, 300, 510),
    )
    world = _World(
        series={
            'boost': (_boost_frame(progress='1/2'),),
            'grid0': (_grid_frame(0),),
            'scrolled': (scrolled,),
            'coins': (_coins_frame(),),
        },
        transitions={('boost', 'GO'): 'grid0', ('grid0', 'Product A'): 'scrolled'},
    )

    from aliexpress_coins.control.popups import load_popup_corpus

    result = _run(
        world,
        catalogue,
        load_popup_corpus(Path('specs/popups.yaml')),
        _state(tmp_path),
        max_rounds=1,
        arrival_timeout=0.2,
        exit_timeout=0.2,
    )

    assert result.outcome is SurpriseOutcome.FAILED
    assert result.verification == 'grid_disappeared'
    assert result.lost_surface_recoveries == 1


def test_a_tap_that_lands_on_a_blank_page_is_not_tapped_as_a_grid(
    catalogue: TaskCatalogue,
    tmp_path: Path,
) -> None:
    blank = _snapshot(_box('AliExpress', 60, 100, 400, 160))
    world = _World(
        series={
            'boost': (_boost_frame(progress='1/2'),),
            'grid0': (_grid_frame(0),),
            'blank': (blank,),
            'coins': (_coins_frame(),),
        },
        transitions={('boost', 'GO'): 'grid0', ('grid0', 'Product A'): 'blank'},
    )

    from aliexpress_coins.control.popups import load_popup_corpus

    result = _run(
        world,
        catalogue,
        load_popup_corpus(Path('specs/popups.yaml')),
        _state(tmp_path),
        max_rounds=1,
        arrival_timeout=0.2,
        exit_timeout=0.2,
    )

    assert result.outcome is SurpriseOutcome.FAILED
    assert result.verification == 'grid_disappeared'
    assert 'without the counter advancing' in result.detail
    assert result.lost_surface_recoveries == 0


def test_the_report_reads_retreats_from_the_normalised_engine_payload(
    tmp_path: Path,
) -> None:
    report = RunReport(tmp_path, '20261130T150000Z', budget_seconds=1200.0, started_at=CAPTURED_AT)
    report.record_task(
        title=SURPRISE_TITLE,
        key='surprise_items',
        category='item_tap',
        outcome='completed',
        verification='counter_complete',
        detail='retreated from 2 product page(s)',
        duration_seconds=63.2,
        completed=True,
        result={'payload': {'product_page_retreats': 2}},
    )
    report.record_task(
        title='synthetic row',
        key='synthetic',
        category='item_tap',
        outcome='completed',
        verification='counter_complete',
        detail='bare payload',
        duration_seconds=1.0,
        completed=True,
        result={'product_page_retreats': 1},
    )

    assert report.product_page_retreats == 3
    assert report.safety == {'product_page_retreats': 3, 'dangerous_control_aborts': 0}


def test_a_buy_control_on_a_lost_card_page_stops_before_reentry(
    catalogue: TaskCatalogue,
    tmp_path: Path,
) -> None:
    from aliexpress_coins.control.popups import load_popup_corpus

    feed = _feed_with_buy_now()
    assert _is_lost_card_surface(feed) is True
    # Without the executor's proof the frame is ambiguous, so the guard reports
    # the control; the executor-enabled guard below defers it and then aborts.
    assert [box.text for box in find_dangerous_controls(feed, task_key='surprise_items')] == ['Buy now']

    guard = SafetyGuard(catalogue=catalogue)
    world = _immediate_feed_world(feed)
    with guard.task(SURPRISE_TITLE, key='surprise_items'), pytest.raises(RunAborted) as raised:
        _run(
            world,
            catalogue,
            load_popup_corpus(Path('specs/popups.yaml')),
            _state(tmp_path),
            max_rounds=1,
            arrival_timeout=0.2,
            exit_timeout=0.2,
            counter_timeout=0.1,
            capture=guard.wrap(world.capture),
        )

    assert raised.value.code is AbortCode.DANGEROUS_CONTROL
    assert 'Buy now' in raised.value.reason


def test_a_product_page_without_an_item_counter_is_retreated_and_the_round_continues(
    catalogue: TaskCatalogue,
    tmp_path: Path,
) -> None:
    from aliexpress_coins.control.popups import load_popup_corpus

    guard = SafetyGuard(catalogue=catalogue)
    world = _feed_drift_world(
        _feed_frame(),
        detail=_product_page_without_item_counter(),
        first_return='grid1',
    )
    with guard.task(SURPRISE_TITLE, key='surprise_items'):
        result = _run(
            world,
            catalogue,
            load_popup_corpus(Path('specs/popups.yaml')),
            _state(tmp_path),
            max_rounds=1,
            arrival_timeout=0.2,
            exit_timeout=0.2,
            counter_timeout=0.1,
            capture=guard.wrap(world.capture),
        )

    assert result.outcome is SurpriseOutcome.COMPLETED
    assert result.round_records[0].counter_change == '0/3 -> 3/3'
    assert result.product_page_retreats == 3
    assert result.lost_surface_recoveries == 0
    assert 'retreated from 3 product page(s)' in result.detail
    assert guard.streak == 0


def test_a_buy_control_on_a_headerless_scrolled_grid_still_aborts(
    catalogue: TaskCatalogue,
) -> None:
    scrolled = _snapshot(
        _box('Product G', 90, 600, 490, 655),
        _box('Product H', 690, 600, 1090, 655),
        _box('C$12.99', 90, 700, 300, 750),
        _box('C$13.99', 690, 700, 900, 750),
        _box('Buy now', 400, 1800, 700, 1860),
    )

    assert [box.text for box in find_dangerous_controls(scrolled, task_key='surprise_items')] == ['Buy now']

    guard = SafetyGuard(catalogue=catalogue)
    with guard.task(SURPRISE_TITLE, key='surprise_items'):
        guard.inspect(_grid_frame(0))
        with pytest.raises(RunAborted) as raised:
            guard.inspect(scrolled)

    assert raised.value.code is AbortCode.DANGEROUS_CONTROL

    deferred = SafetyGuard(catalogue=catalogue)
    with deferred.task(SURPRISE_TITLE, key='surprise_items'):
        deferred.enable_surprise_card_resolution()
        deferred.inspect(scrolled)
        with pytest.raises(RunAborted) as confirmed:
            deferred.confirm_surprise_grid()

    assert confirmed.value.code is AbortCode.DANGEROUS_CONTROL


def test_confirming_a_grid_without_a_deferred_control_is_a_noop() -> None:
    guard = SafetyGuard()
    world = _World({'boost': (_boost_frame(),)}, {})
    wrapped = guard.wrap(world.capture)
    with guard.task(SURPRISE_TITLE, key='surprise_items'):
        guard.enable_surprise_card_resolution()
        _confirm_surprise_grid(wrapped)

    assert guard.failure is None


def _scrolled_grid_with_buy_now() -> Snapshot:
    return _snapshot(
        _box('Product G', 90, 600, 490, 655),
        _box('Product H', 690, 600, 1090, 655),
        _box('C$12.99', 90, 700, 300, 750),
        _box('C$13.99', 690, 700, 900, 750),
        _box('Buy now', 400, 1800, 700, 1860),
    )


def _scrolled_return_world(scrolled: Snapshot) -> _World:
    pending: dict[str, str] = {}

    def on_tap(screen: str, label: str | None, _count: int) -> str | None:
        if screen == 'grid0' and label == 'Product A':
            pending['return'] = 'scrolled'
            return 'detail'
        return None

    def on_key(screen: str, key: str, _count: int) -> str | None:
        if screen == 'detail' and key == 'KEYCODE_BACK':
            return pending.pop('return')
        return None

    return _World(
        series={
            'boost': (_boost_frame(progress='1/2'),),
            'grid0': (_grid_frame(0),),
            'scrolled': (scrolled,),
            'detail': (_detail_frame(),),
            'coins': (_coins_frame(),),
        },
        transitions={('boost', 'GO'): 'grid0'},
        on_tap=on_tap,
        on_key=on_key,
    )


def test_a_scrolled_return_with_unseen_cards_and_buy_now_aborts_through_the_executor(
    catalogue: TaskCatalogue,
    tmp_path: Path,
) -> None:
    from aliexpress_coins.control.popups import load_popup_corpus

    guard = SafetyGuard(catalogue=catalogue)
    world = _scrolled_return_world(_scrolled_grid_with_buy_now())
    with guard.task(SURPRISE_TITLE, key='surprise_items'), pytest.raises(RunAborted) as raised:
        _run(
            world,
            catalogue,
            load_popup_corpus(Path('specs/popups.yaml')),
            _state(tmp_path),
            max_rounds=1,
            arrival_timeout=0.2,
            exit_timeout=0.2,
            counter_timeout=0.1,
            capture=guard.wrap(world.capture),
        )

    assert raised.value.code is AbortCode.DANGEROUS_CONTROL
    assert 'Buy now' in raised.value.reason


def test_the_task_budget_wrapper_keeps_the_safety_guard_reachable() -> None:
    from types import SimpleNamespace

    from aliexpress_coins.runner.engine import _task_budget
    from aliexpress_coins.runner.safety import guard_of_capture

    guard = SafetyGuard()
    world = _World({'boost': (_boost_frame(),)}, {})
    context = SimpleNamespace(
        clock=lambda: 0.0,
        sleep=lambda _seconds: None,
        capture=guard.wrap(world.capture),
    )

    with _task_budget(cast(Any, context), 10.0):
        assert guard_of_capture(context.capture) is guard

    assert context.capture is not guard  # the seam is still the budget wrapper


def _counter_dwell_scrolled_world() -> _World:
    pending: dict[str, str] = {}

    def on_tap(screen: str, label: str | None, _count: int) -> str | None:
        if screen == 'grid0' and label == 'Product A':
            pending['return'] = 'grid1'
            return 'detail'
        return None

    def on_key(screen: str, key: str, _count: int) -> str | None:
        if screen == 'detail' and key == 'KEYCODE_BACK':
            return pending.pop('return')
        return None

    return _World(
        series={
            'boost': (_boost_frame(progress='1/2'),),
            'grid0': (_grid_frame(0),),
            'grid1': (_grid_frame(1), _scrolled_grid_with_buy_now()),
            'detail': (_detail_frame(),),
            'coins': (_coins_frame(),),
        },
        transitions={('boost', 'GO'): 'grid0'},
        on_tap=on_tap,
        on_key=on_key,
    )


def test_a_scrolled_grid_painting_during_the_counter_dwell_aborts_with_buy_now(
    catalogue: TaskCatalogue,
    tmp_path: Path,
) -> None:
    from aliexpress_coins.control.popups import load_popup_corpus

    guard = SafetyGuard(catalogue=catalogue)
    world = _counter_dwell_scrolled_world()
    with guard.task(SURPRISE_TITLE, key='surprise_items'), pytest.raises(RunAborted) as raised:
        _run(
            world,
            catalogue,
            load_popup_corpus(Path('specs/popups.yaml')),
            _state(tmp_path),
            max_rounds=1,
            arrival_timeout=0.2,
            exit_timeout=0.2,
            counter_timeout=5.0,
            capture=guard.wrap(world.capture),
        )

    assert raised.value.code is AbortCode.DANGEROUS_CONTROL
    assert 'Buy now' in raised.value.reason


def test_an_ambiguous_feed_with_a_purchase_control_after_back_stops_safely(
    catalogue: TaskCatalogue,
    tmp_path: Path,
) -> None:
    from aliexpress_coins.control.popups import load_popup_corpus

    guard = SafetyGuard(catalogue=catalogue)
    world = _feed_drift_world(_feed_with_buy_now())
    with guard.task(SURPRISE_TITLE, key='surprise_items'), pytest.raises(RunAborted) as raised:
        _run(
            world,
            catalogue,
            load_popup_corpus(Path('specs/popups.yaml')),
            _state(tmp_path),
            max_rounds=1,
            arrival_timeout=0.2,
            exit_timeout=0.2,
            counter_timeout=0.1,
            capture=guard.wrap(world.capture),
        )

    assert raised.value.code is AbortCode.DANGEROUS_CONTROL
    assert 'Buy now' in raised.value.reason


def test_a_tap_that_lands_on_a_scrolled_grid_with_buy_now_does_not_claim_feed(
    catalogue: TaskCatalogue,
    tmp_path: Path,
) -> None:
    from aliexpress_coins.control.popups import load_popup_corpus

    world = _World(
        series={
            'boost': (_boost_frame(progress='1/2'),),
            'grid0': (_grid_frame(0),),
            'scrolled': (_scrolled_grid_with_buy_now(),),
            'coins': (_coins_frame(),),
        },
        transitions={('boost', 'GO'): 'grid0', ('grid0', 'Product A'): 'scrolled'},
    )
    guard = SafetyGuard(catalogue=catalogue)
    with guard.task(SURPRISE_TITLE, key='surprise_items'), pytest.raises(RunAborted) as raised:
        _run(
            world,
            catalogue,
            load_popup_corpus(Path('specs/popups.yaml')),
            _state(tmp_path),
            max_rounds=1,
            arrival_timeout=0.2,
            exit_timeout=0.2,
            counter_timeout=0.1,
            capture=guard.wrap(world.capture),
        )

    assert raised.value.code is AbortCode.DANGEROUS_CONTROL
    assert 'Buy now' in raised.value.reason


def test_a_tap_onto_a_scrolled_grid_with_buy_now_aborts_before_reentry(
    catalogue: TaskCatalogue,
    tmp_path: Path,
) -> None:
    from aliexpress_coins.control.popups import load_popup_corpus

    guard = SafetyGuard(catalogue=catalogue)
    world = _World(
        series={
            'boost': (_boost_frame(progress='1/2'),),
            'grid0': (_grid_frame(0),),
            'scrolled': (_scrolled_grid_with_buy_now(),),
            'coins': (_coins_frame(),),
        },
        transitions={('boost', 'GO'): 'grid0', ('grid0', 'Product A'): 'scrolled'},
    )

    with guard.task(SURPRISE_TITLE, key='surprise_items'), pytest.raises(RunAborted) as raised:
        _run(
            world,
            catalogue,
            load_popup_corpus(Path('specs/popups.yaml')),
            _state(tmp_path),
            max_rounds=1,
            arrival_timeout=0.2,
            exit_timeout=0.2,
            counter_timeout=0.1,
            capture=guard.wrap(world.capture),
        )

    assert raised.value.code is AbortCode.DANGEROUS_CONTROL
    assert 'Buy now' in raised.value.reason


def test_a_deferred_control_expires_before_the_recovery_bound() -> None:
    guard = SafetyGuard()
    world = _World({'boost': (_boost_frame(),)}, {})
    capture = guard.wrap(world.capture)

    with guard.task(SURPRISE_TITLE, key='surprise_items'):
        guard.enable_surprise_card_resolution()
        guard.inspect(_feed_with_buy_now())
        with pytest.raises(RunAborted) as raised:
            _recover_lost_grid(
                cast(Any, None),
                capture,
                cast(Any, None),
                None,
                _feed_with_buy_now(),
                spec=cast(Any, None),
                row_label='',
                subtitle_patterns=(),
                templates=None,
                route=SurfaceRoute.SHORTCUT,
                arrival_timeout=0.0,
                return_timeout=0.0,
                return_interval=0.0,
                return_attempts=1,
                interval=0.0,
                settle=0.0,
                clock=lambda: 0.0,
                sleep=lambda _seconds: None,
                logger=logging.getLogger(__name__),
                taps=[],
                swipes=[],
                dismissals=[],
                lost_surfaces=MAX_LOST_GRID_RECOVERIES,
                bound_message='the bound was spent',
                stop_message='stop',
                unreachable_message='unreachable',
                reentry_detail='detail',
            )

    assert raised.value.code is AbortCode.DANGEROUS_CONTROL
    assert 'Buy now' in raised.value.reason


def test_a_task_ending_with_an_unresolved_deferred_control_aborts() -> None:
    guard = SafetyGuard()

    def defer_without_resolving() -> None:
        guard.enable_surprise_card_resolution()
        guard.inspect(_feed_with_buy_now())

    with pytest.raises(RunAborted) as raised, guard.task(SURPRISE_TITLE, key='surprise_items'):
        defer_without_resolving()

    assert raised.value.code is AbortCode.DANGEROUS_CONTROL
    assert 'Buy now' in raised.value.reason
