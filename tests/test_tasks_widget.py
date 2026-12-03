"""The widget row: add, bind, use, verify and remove (#204)."""

from __future__ import annotations

import logging
import random
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from aliexpress_coins.control.controller import Controller
from aliexpress_coins.control.popups import PopupCorpus, load_popup_corpus
from aliexpress_coins.perception.geometry import DeviceGeometry
from aliexpress_coins.perception.scroll import ScrollOutcome, ScrollResult
from aliexpress_coins.perception.snapshot import Snapshot, TextBox
from aliexpress_coins.perception.state import classify
from aliexpress_coins.runner.errors import RunInterrupted
from aliexpress_coins.runner.state import DailyStateStore
from aliexpress_coins.tasks import widget
from aliexpress_coins.tasks.catalogue import DecisionKind, TaskCatalogue, TaskCategory, load_task_catalogue
from aliexpress_coins.tasks.discovery import CoinPageWait, RosterEntry, enumerate_roster
from aliexpress_coins.tasks.dispatch import DispatchGate
from aliexpress_coins.tasks.errors import TaskError
from aliexpress_coins.tasks.surface import SurfaceRoute
from aliexpress_coins.tasks.widget import WidgetOutcome, run_widget_task

widget_module = widget

ROOT = Path(__file__).resolve().parents[1]
CATALOGUE_PATH = ROOT / 'specs' / 'tasks.yaml'
CORPUS_PATH = ROOT / 'specs' / 'popups.yaml'
CAPTURED_AT = datetime(2026, 12, 3, 15, 0, tzinfo=UTC)


class _Device:
    def __init__(self) -> None:
        self.taps: list[tuple[int, int]] = []
        self.swipes: list[tuple[int, int, int, int, int]] = []
        self.drags: list[tuple[int, int, int, int, int]] = []
        self.keys: list[str] = []

    def tap(self, x: int, y: int) -> None:
        self.taps.append((x, y))

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int) -> None:
        self.swipes.append((x1, y1, x2, y2, duration_ms))

    def keyevent(self, key: str) -> None:
        self.keys.append(key)

    def draganddrop(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int) -> None:
        self.drags.append((x1, y1, x2, y2, duration_ms))


class _Capture:
    def __init__(self, frames: Sequence[Snapshot]) -> None:
        self._frames = tuple(frames)
        self._index = 0

    def capture(self) -> Snapshot:
        frame = self._frames[min(self._index, len(self._frames) - 1)]
        self._index += 1
        return frame


class _Clock:
    def __init__(self) -> None:
        self.value = 0.0

    def __call__(self) -> float:
        self.value += 1.0
        return self.value

    def sleep(self, seconds: float) -> None:
        self.value += seconds


class _Probe:
    def __init__(self, readings: Sequence[bool | None]) -> None:
        self._readings = iter(readings)

    def __call__(self) -> bool | None:
        return next(self._readings, False)


class _Routes:
    def __init__(self) -> None:
        self.routes: list[SurfaceRoute] = []

    def __call__(self, route: SurfaceRoute) -> None:
        self.routes.append(route)


def _box(text: str, left: float, top: float, right: float, bottom: float) -> TextBox:
    return TextBox(
        text=text,
        box=((left, top), (right, top), (right, bottom), (left, bottom)),
        score=0.99,
    )


def _snapshot(*boxes: TextBox, shade: str = 'white') -> Snapshot:
    return Snapshot(
        image=Image.new('RGB', (1200, 2000), shade),
        boxes=boxes,
        captured_at=CAPTURED_AT,
        geometry=DeviceGeometry.from_frame(1200, 2000, density=240, sdk=35),
    )


def _coin_page_with_widget_row(balance: str = '260') -> Snapshot:
    return _snapshot(
        _box('Coins', 105, 193, 255, 242),
        _box('Coins credits to redeem', 100, 330, 700, 380),
        _box('Daily coins', 100, 560, 500, 610),
        _box(balance, 100, 400, 260, 460),
        _box('Add & start using our widget', 246, 1224, 806, 1277),
        _box('Add our widget to your', 246, 1305, 670, 1356),
        _box('homescreen to use', 247, 1359, 601, 1405),
        _box('GO', 958, 1319, 1057, 1398),
        _box('+1', 326, 1447, 376, 1489),
    )


def _coin_page(balance: str = '260') -> Snapshot:
    return _snapshot(
        _box('Coins', 105, 193, 255, 242),
        _box('Coins credits to redeem', 100, 330, 700, 380),
        _box('Daily coins', 100, 560, 500, 610),
        _box(balance, 100, 400, 260, 460),
    )


def _widget_sheet(*, with_add: bool = True) -> Snapshot:
    boxes = [
        _box('Get extra +5', 304, 321, 750, 391),
        _box('daily', 714, 319, 899, 402),
        _box('By checking in with coins widget', 103, 401, 1087, 483),
        _box('Daily Coins', 304, 856, 466, 896),
        _box('Coins widget', 344, 1258, 621, 1313),
        _box('2 x 2', 573, 1732, 628, 1758),
    ]
    if with_add:
        boxes.append(_box('Add widget & get01', 345, 1640, 852, 1701))
    return _snapshot(*boxes, shade='#f3d9a4')


def _pin_dialog() -> Snapshot:
    return _snapshot(
        _box('AliExpress', 511, 1225, 691, 1271),
        _box('Daily Coins', 453, 1378, 588, 1416),
        _box('Coins widget', 533, 1699, 667, 1732),
        _box('2 x 2', 573, 1732, 628, 1758),
        _box('Cancel', 690, 1852, 767, 1884),
        _box('Add to home screen', 824, 1853, 1022, 1882),
    )


def _app_page() -> Snapshot:
    return _snapshot(
        _box('Coins', 105, 193, 255, 242),
        _box('Coins credits to redeem', 60, 569, 552, 616),
        _box('Daily coins', 66, 919, 319, 978),
    )


def _home_widget() -> Snapshot:
    return _snapshot(
        _box('Day-11 check-in', 150, 334, 335, 367),
        _box('5', 187, 429, 214, 468),
        _box('Check in now', 111, 483, 258, 510),
        _box('261', 136, 583, 201, 620),
        shade='#3d6f70',
    )


def _home_without_widget() -> Snapshot:
    return _snapshot(
        _box('Home Assistant', 77, 377, 237, 403),
        _box('Speedtest', 991, 377, 1095, 405),
        _box('Maps', 124, 652, 188, 683),
        shade='#3d6f70',
    )


@pytest.fixture(scope='module')
def catalogue() -> TaskCatalogue:
    return load_task_catalogue(CATALOGUE_PATH)


@pytest.fixture(scope='module')
def corpus() -> PopupCorpus:
    return load_popup_corpus(CORPUS_PATH)


def _entry(frame: Snapshot, catalogue: TaskCatalogue) -> RosterEntry:
    roster = enumerate_roster(frame, catalogue)
    entry = next(item for item in roster.entries if item.key == 'coins_widget')
    return DispatchGate(catalogue).authorize(entry)


def _state(tmp_path: Path) -> DailyStateStore:
    return DailyStateStore(tmp_path / 'state', clock=lambda: CAPTURED_AT)


def _run(
    tmp_path: Path,
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
    frames: Sequence[Snapshot],
    *,
    probe: Sequence[bool | None] = (False, True, False),
    app_foreground: bool | None = True,
    initial: Snapshot | None = None,
    existing_state: bool = False,
) -> tuple[Any, _Device, _Routes, DailyStateStore]:
    frame = initial if initial is not None else _coin_page_with_widget_row()
    entry = _entry(frame, catalogue)
    state = _state(tmp_path)
    if existing_state:
        state.record('coins_widget', balance=260)
    device = _Device()
    routes = _Routes()
    result = run_widget_task(
        Controller.from_frame(device, frame, rng=random.Random(0)),
        _Capture(frames),
        corpus,
        state,
        entry,
        navigate=routes,
        snapshot=frame,
        widget_present=_Probe(probe),
        app_foreground=lambda: app_foreground,
        clock=_Clock(),
        sleep=_Clock().sleep,
    )
    return result, device, routes, state


def _happy_frames(balance: str = '261') -> tuple[Snapshot, ...]:
    return (
        _widget_sheet(),
        _pin_dialog(),
        _app_page(),
        _home_widget(),
        _app_page(),
        _coin_page(balance),
        _coin_page(balance),
        _home_widget(),
    )


def test_the_widget_is_added_used_verified_and_removed(
    tmp_path: Path,
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
) -> None:
    result, device, routes, state = _run(tmp_path, catalogue, corpus, _happy_frames())

    assert result.outcome is WidgetOutcome.COMPLETED
    assert result.completed is True
    assert result.verification == 'balance_delta'
    assert (result.balance_before, result.balance_after) == (260.0, 261.0)
    assert result.widget_created is True
    assert result.widget_bound is True
    assert result.widget_launched is True
    assert result.widget_removed is True
    assert result.recorded is True
    assert [tap.label for tap in result.taps] == [
        'Add & start using our widget',
        'Add widget & get',
        'Add to home screen',
        'Check in now',
    ]
    assert len(result.drags) == 1
    assert result.drags[0].label == 'Coins widget'
    assert device.keys == ['KEYCODE_HOME', 'KEYCODE_HOME']
    assert routes.routes == [SurfaceRoute.SHORTCUT]
    assert state.count('coins_widget') == 1


def test_a_preexisting_widget_is_reused_and_still_removed(
    tmp_path: Path,
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
) -> None:
    result, _device, _routes, _state = _run(
        tmp_path,
        catalogue,
        corpus,
        _happy_frames(),
        probe=(True, True, False),
    )

    assert result.outcome is WidgetOutcome.COMPLETED
    assert result.widget_created is False
    assert result.widget_removed is True


def test_a_daily_limit_skips_without_touching_the_device(
    tmp_path: Path,
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
) -> None:
    result, device, _routes, _state = _run(
        tmp_path,
        catalogue,
        corpus,
        (),
        existing_state=True,
    )

    assert result.outcome is WidgetOutcome.SKIPPED
    assert result.verification == 'daily_limit'
    assert device.taps == []
    assert device.drags == []


def test_a_missing_sheet_is_not_a_credit(
    tmp_path: Path,
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
) -> None:
    result, _device, routes, _state = _run(
        tmp_path,
        catalogue,
        corpus,
        (_coin_page('260'),),
        probe=(False,),
    )

    assert result.outcome is WidgetOutcome.FAILED
    assert result.verification == 'widget_sheet_absent'
    assert routes.routes == [SurfaceRoute.SHORTCUT]


def test_a_sheet_without_an_add_control_is_reported(
    tmp_path: Path,
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
) -> None:
    result, _device, _routes, _state = _run(
        tmp_path,
        catalogue,
        corpus,
        (_widget_sheet(with_add=False),),
        probe=(False,),
    )

    assert result.outcome is WidgetOutcome.FAILED
    assert result.verification == 'widget_sheet_no_add'
    assert result.widget_created is False


def test_a_missing_pin_dialog_is_reported(
    tmp_path: Path,
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
) -> None:
    result, _device, _routes, _state = _run(
        tmp_path,
        catalogue,
        corpus,
        (_widget_sheet(), _coin_page('260')),
        probe=(False,),
    )

    assert result.outcome is WidgetOutcome.FAILED
    assert result.verification == 'widget_pin_sheet_absent'
    assert result.widget_bound is False


def test_a_pin_that_never_binds_is_not_evidence(
    tmp_path: Path,
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
) -> None:
    result, _device, _routes, _state = _run(
        tmp_path,
        catalogue,
        corpus,
        (_widget_sheet(), _pin_dialog()),
        probe=(False, False),
    )

    assert result.outcome is WidgetOutcome.FAILED
    assert result.verification == 'widget_not_bound'
    assert result.widget_bound is False


def test_a_bound_widget_that_cannot_be_launched_is_cleaned_up(
    tmp_path: Path,
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
) -> None:
    result, _device, _routes, _state = _run(
        tmp_path,
        catalogue,
        corpus,
        (_widget_sheet(), _pin_dialog(), _app_page(), _home_without_widget()),
        probe=(False, True, True),
        app_foreground=False,
    )

    assert result.outcome is WidgetOutcome.FAILED
    assert result.verification == 'widget_launch_failed'
    assert result.widget_bound is True
    assert result.widget_removed is False
    assert 'remove the widget manually' in result.detail


def test_a_launched_widget_without_a_balance_delta_is_not_a_completion(
    tmp_path: Path,
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
) -> None:
    result, _device, _routes, state = _run(
        tmp_path,
        catalogue,
        corpus,
        (
            _widget_sheet(),
            _pin_dialog(),
            _app_page(),
            _home_widget(),
            _app_page(),
            _coin_page('260'),
            *(_coin_page('260') for _ in range(10)),
            _home_widget(),
        ),
    )

    assert result.outcome is WidgetOutcome.FAILED
    assert result.verification == 'widget_no_credit'
    assert result.widget_removed is True
    assert state.count('coins_widget') == 0


def test_a_credit_that_cannot_be_cleaned_up_is_still_reported_honestly(
    tmp_path: Path,
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
) -> None:
    result, _device, _routes, state = _run(
        tmp_path,
        catalogue,
        corpus,
        _happy_frames(),
        probe=(False, True, *([True] * 20)),
    )

    assert result.outcome is WidgetOutcome.COMPLETED
    assert result.widget_removed is False
    assert 'remove it manually' in result.detail
    assert state.count('coins_widget') == 1


def test_invalid_bounds_are_rejected_before_the_device_is_touched(
    tmp_path: Path,
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
) -> None:
    frame = _coin_page_with_widget_row()
    entry = _entry(frame, catalogue)
    controller = Controller.from_frame(_Device(), frame, rng=random.Random(0))
    state = _state(tmp_path)

    with pytest.raises(ValueError, match='modal_timeout must be positive'):
        run_widget_task(
            controller,
            _Capture(()),
            corpus,
            state,
            entry,
            navigate=_Routes(),
            snapshot=frame,
            modal_timeout=0.0,
        )
    with pytest.raises(ValueError, match='interval must be positive'):
        run_widget_task(
            controller,
            _Capture(()),
            corpus,
            state,
            entry,
            navigate=_Routes(),
            snapshot=frame,
            interval=0.0,
        )
    with pytest.raises(ValueError, match='settle must not be negative'):
        run_widget_task(
            controller,
            _Capture(()),
            corpus,
            state,
            entry,
            navigate=_Routes(),
            snapshot=frame,
            settle=-0.1,
        )


def test_a_non_widget_category_is_rejected(
    tmp_path: Path,
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
) -> None:
    frame = _coin_page_with_widget_row()
    entry = _entry(frame, catalogue)
    assert entry.spec is not None
    bad = entry.spec.model_copy(update={'category': TaskCategory.QUIZ})
    fake = replace(entry, decision=replace(entry.decision, spec=bad))
    with pytest.raises(TaskError, match='not a widget task'):
        run_widget_task(
            Controller.from_frame(_Device(), frame, rng=random.Random(0)),
            _Capture(()),
            corpus,
            _state(tmp_path),
            fake,
            navigate=_Routes(),
            snapshot=frame,
        )


def test_a_row_without_a_dispatch_authorization_is_rejected(
    tmp_path: Path,
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
) -> None:
    frame = _coin_page_with_widget_row()
    entry = _entry(frame, catalogue)
    fake = replace(entry, authorization=None)
    with pytest.raises(TaskError, match='no dispatch authorization'):
        run_widget_task(
            Controller.from_frame(_Device(), frame, rng=random.Random(0)),
            _Capture(()),
            corpus,
            _state(tmp_path),
            fake,
            navigate=_Routes(),
            snapshot=frame,
        )


def test_a_denied_row_is_rejected(
    tmp_path: Path,
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
) -> None:
    frame = _coin_page_with_widget_row()
    entry = _entry(frame, catalogue)
    denied = replace(entry.decision, decision=DecisionKind.DENY, rule='test', reason='refused for the test')
    fake = replace(entry, decision=denied)
    with pytest.raises(TaskError, match='not dispatchable: refused for the test'):
        run_widget_task(
            Controller.from_frame(_Device(), frame, rng=random.Random(0)),
            _Capture(()),
            corpus,
            _state(tmp_path),
            fake,
            navigate=_Routes(),
            snapshot=frame,
        )


def test_a_launch_is_inferred_from_the_page_when_foreground_is_unknown(
    tmp_path: Path,
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
) -> None:
    result, _device, _routes, _state = _run(
        tmp_path,
        catalogue,
        corpus,
        _happy_frames(),
        app_foreground=None,
    )

    assert result.outcome is WidgetOutcome.COMPLETED
    assert result.widget_launched is True


def test_a_widget_found_after_paging_is_used(
    tmp_path: Path,
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
) -> None:
    frames = (
        _widget_sheet(),
        _pin_dialog(),
        _app_page(),
        _home_without_widget(),
        _home_widget(),
        _app_page(),
        _coin_page('261'),
        _coin_page('261'),
        _home_widget(),
    )
    result, device, _routes, _state = _run(tmp_path, catalogue, corpus, frames)

    assert result.outcome is WidgetOutcome.COMPLETED
    assert device.swipes, 'the executor should search the home pages'
    assert result.widget_launched is True


def test_a_widget_that_vanishes_before_removal_is_reported(
    tmp_path: Path,
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
) -> None:
    frames = (*_happy_frames()[:-1], _home_without_widget())
    result, _device, _routes, _state = _run(tmp_path, catalogue, corpus, frames)

    assert result.outcome is WidgetOutcome.COMPLETED
    assert result.widget_removed is False
    assert 'remove it manually' in result.detail


def test_an_unreadable_balance_after_the_launch_is_not_a_completion(
    tmp_path: Path,
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
) -> None:
    frames = (
        _widget_sheet(),
        _pin_dialog(),
        _app_page(),
        _home_widget(),
        _app_page(),
        *(_snapshot() for _ in range(8)),
        _home_widget(),
    )
    result, _device, _routes, state = _run(tmp_path, catalogue, corpus, frames)

    assert result.outcome is WidgetOutcome.FAILED
    assert result.verification == 'balance_unreadable_after'
    assert state.count('coins_widget') == 0


def test_the_widget_result_serializes_for_the_run_report(
    tmp_path: Path,
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
) -> None:
    result, _device, _routes, _state = _run(tmp_path, catalogue, corpus, _happy_frames())

    payload = result.as_dict()
    assert payload['outcome'] == 'completed'
    assert payload['widget_bound'] is True
    assert payload['widget_removed'] is True
    assert payload['taps']
    assert payload['drags']


def _boost_with_widget_row() -> Snapshot:
    return _snapshot(
        _box('Earn more coins', 15, 480, 816, 546),
        _box('Add & start using our widget', 252, 1224, 806, 1277),
        _box('Add our widget to your homescreen to use', 252, 1305, 852, 1408),
        _box('GO', 958, 1319, 1057, 1398),
        _box('+1', 326, 1447, 376, 1489),
    )


def _boost_without_widget(shade: str = 'white') -> Snapshot:
    return _snapshot(
        _box('Earn more coins', 15, 480, 816, 546),
        _box('Take the coins quiz', 252, 700, 852, 760),
        _box('Each correct answer grants you', 252, 780, 852, 830),
        _box('GO', 970, 700, 1045, 780),
        shade=shade,
    )


def test_a_row_that_is_gone_is_skipped(
    tmp_path: Path,
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
) -> None:
    entry = _entry(_coin_page_with_widget_row(), catalogue)
    first = _boost_without_widget('white')
    frames = tuple(_boost_without_widget('white' if i % 2 == 0 else '#d8d8d8') for i in range(40))
    result = run_widget_task(
        Controller.from_frame(_Device(), first, rng=random.Random(0)),
        _Capture(frames),
        corpus,
        _state(tmp_path),
        entry,
        navigate=_Routes(),
        snapshot=first,
        clock=_Clock(),
        sleep=_Clock().sleep,
    )

    assert result.outcome is WidgetOutcome.SKIPPED
    assert result.verification == 'row_vanished'


def test_a_balance_that_cannot_be_read_before_the_tap_is_not_a_dispatch(
    tmp_path: Path,
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
) -> None:
    first = _boost_with_widget_row()
    entry = _entry(first, catalogue)
    frames = tuple(_snapshot() for _ in range(20))
    result = run_widget_task(
        Controller.from_frame(_Device(), first, rng=random.Random(0)),
        _Capture(frames),
        corpus,
        _state(tmp_path),
        entry,
        navigate=_Routes(),
        snapshot=first,
        clock=_Clock(),
        sleep=_Clock().sleep,
    )

    assert result.outcome is WidgetOutcome.FAILED
    assert result.verification == 'balance_unreadable_before'


def test_a_direct_credit_without_the_measured_sheet_is_a_completion(
    tmp_path: Path,
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
) -> None:
    result, _device, routes, state = _run(
        tmp_path,
        catalogue,
        corpus,
        (_coin_page('261'), _coin_page('261')),
        probe=(False,),
    )

    assert result.outcome is WidgetOutcome.COMPLETED
    assert result.verification == 'balance_delta'
    assert routes.routes == [SurfaceRoute.SHORTCUT]
    assert state.count('coins_widget') == 1


def test_a_row_that_does_not_settle_before_the_tap_is_not_tapped(
    tmp_path: Path,
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
) -> None:
    first = _coin_page_with_widget_row()
    entry = _entry(first, catalogue)
    frames = tuple(_boost_without_widget('white' if i % 2 == 0 else '#d8d8d8') for i in range(40))
    result = run_widget_task(
        Controller.from_frame(_Device(), first, rng=random.Random(0)),
        _Capture(frames),
        corpus,
        _state(tmp_path),
        entry,
        navigate=_Routes(),
        snapshot=first,
        settle=0.1,
        clock=_Clock(),
        sleep=_Clock().sleep,
    )

    assert result.outcome is WidgetOutcome.FAILED
    assert result.verification == 'row_not_settled'


def test_the_presence_probe_helpers_do_not_assume_an_answer() -> None:
    assert widget._read_widget_presence(None, logging.getLogger(__name__)) is None
    assert (
        widget._wait_for_widget_bound(
            None,
            timeout=1.0,
            interval=0.1,
            clock=_Clock(),
            sleep=_Clock().sleep,
            log=logging.getLogger(__name__),
        )
        is None
    )
    labels: list[str] = []
    widget._capture_log(labels, 'home key failed')
    assert labels == ['home key failed']

    def boom() -> bool | None:
        raise RuntimeError('dumpsys failed')

    assert widget._read_widget_presence(boom, logging.getLogger(__name__)) is None


def test_the_add_control_fallback_tolerates_ocr_appended_copy() -> None:
    frame = _snapshot(_box('Add widget to home screen', 345, 1640, 852, 1701))

    match = widget._find_add_control(frame)

    assert match is not None
    assert match.text == 'Add widget to home screen'


def test_surface_loss_is_reported_without_a_tap(
    tmp_path: Path,
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
) -> None:
    entry = _entry(_coin_page_with_widget_row(), catalogue)
    blank = _snapshot()
    result = run_widget_task(
        Controller.from_frame(_Device(), blank, rng=random.Random(0)),
        _Capture(tuple(blank for _ in range(20))),
        corpus,
        _state(tmp_path),
        entry,
        navigate=_Routes(),
        snapshot=blank,
        clock=_Clock(),
        sleep=_Clock().sleep,
    )

    assert result.outcome is WidgetOutcome.FAILED
    assert result.verification == 'surface_lost'


def test_the_home_helpers_report_a_missing_widget_without_a_tap(tmp_path: Path) -> None:
    frame = _home_without_widget()
    controller = Controller.from_frame(_Device(), frame, rng=random.Random(0))
    capture = _Capture(tuple(frame for _ in range(20)))
    log = logging.getLogger(__name__)

    launched = widget._launch_from_widget(
        controller,
        capture,
        timeout=1.0,
        interval=0.1,
        clock=_Clock(),
        sleep=_Clock().sleep,
        app_foreground=None,
        labels=[],
        taps=[],
        log=log,
    )
    removed = widget._remove_created_widget(
        controller,
        capture,
        widget_present=lambda: True,
        interval=0.1,
        clock=_Clock(),
        sleep=_Clock().sleep,
        log=log,
    )

    assert launched is False
    assert removed is False


def test_the_widget_box_recognises_each_home_marker() -> None:
    assert widget._widget_box(_home_widget()) is not None
    coins_only = _snapshot(_box('Coins widget', 344, 1258, 621, 1313))
    assert widget._widget_box(coins_only) is not None
    assert widget._widget_box(_home_without_widget()) is None


def test_closing_the_app_sheet_taps_got_it_when_it_is_offered() -> None:
    frame = _snapshot(_box('Got it', 500, 1600, 700, 1660))
    attempt = widget._Attempt(labels=[], taps=[], drags=[])
    device = _Device()
    controller = Controller.from_frame(device, frame, rng=random.Random(0))

    widget._close_app_sheet(controller, _Capture((frame,)), attempt)

    assert [tap.label for tap in attempt.taps] == ['Got it']
    assert device.taps


def test_the_add_control_fallback_matches_a_short_label() -> None:
    frame = _snapshot(_box('Add widget', 345, 1640, 852, 1701))

    match = widget._find_add_control(frame)

    assert match is not None
    assert match.text == 'Add widget'


def test_an_exact_add_label_is_found_without_the_fallback() -> None:
    frame = _snapshot(_box('Add widget & get', 345, 1640, 852, 1701))

    match = widget._find_add_control(frame)

    assert match is not None
    assert match.text == 'Add widget & get'


def test_an_unreadable_binding_probe_is_not_a_bind(
    tmp_path: Path,
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
) -> None:
    result, _device, _routes, _state = _run(
        tmp_path,
        catalogue,
        corpus,
        (_widget_sheet(), _pin_dialog()),
        probe=(False, None, None, None),
    )

    assert result.outcome is WidgetOutcome.FAILED
    assert result.verification == 'widget_unverified'


def _broken_home_device() -> _Device:
    class _BrokenKeys(_Device):
        def keyevent(self, key: str) -> None:
            raise RuntimeError('home key is unavailable')

    return _BrokenKeys()


def test_a_home_key_failure_is_reported_without_a_tap() -> None:
    frame = _home_widget()
    controller = Controller.from_frame(_broken_home_device(), frame, rng=random.Random(0))
    labels: list[str] = []

    found = widget._home_widget(
        controller,
        _Capture((frame,)),
        timeout=0.5,
        interval=0.1,
        clock=_Clock(),
        sleep=_Clock().sleep,
        labels=labels,
    )

    assert found is None
    assert labels
    assert 'home key failed' in labels[0]


def test_an_unconfirmed_launch_returns_false() -> None:
    frame = _home_widget()
    controller = Controller.from_frame(_Device(), frame, rng=random.Random(0))
    capture = _Capture((frame, *(_home_without_widget() for _ in range(20))))
    taps: list[Any] = []

    launched = widget._launch_from_widget(
        controller,
        capture,
        timeout=2.0,
        interval=0.1,
        clock=_Clock(),
        sleep=_Clock().sleep,
        app_foreground=lambda: False,
        labels=[],
        taps=taps,
        log=logging.getLogger(__name__),
    )

    assert launched is False


def test_removal_without_a_probe_is_not_claimed() -> None:
    frame = _home_widget()
    controller = Controller.from_frame(_Device(), frame, rng=random.Random(0))

    removed = widget._remove_created_widget(
        controller,
        _Capture((frame,)),
        widget_present=None,
        interval=0.1,
        clock=_Clock(),
        sleep=_Clock().sleep,
        log=logging.getLogger(__name__),
    )

    assert removed is False


def test_surface_failure_appends_its_note(
    catalogue: TaskCatalogue,
) -> None:
    frame = _snapshot()
    entry = _entry(_coin_page_with_widget_row(), catalogue)
    assert entry.spec is not None
    found: ScrollResult[TextBox] = ScrollResult(
        outcome=ScrollOutcome.ATTEMPTS,
        target=None,
        frames=(frame,),
        attempts=(),
    )
    attempt = widget._Attempt(labels=[], taps=[], drags=[])

    result = widget._surface_failure(
        entry.spec,
        entry.title,
        found,
        done_before=0,
        balance_before=None,
        stage='the test read',
        note='and the note',
        attempt=attempt,
    )

    assert 'and the note' in result.detail


def test_waiting_for_a_label_without_a_label_list_is_supported() -> None:
    frame = _snapshot(_box('Add to home screen', 824, 1853, 1022, 1882))

    found = widget._wait_for_label(
        _Capture((frame,)),
        'Add to home screen',
        timeout=1.0,
        interval=0.1,
        clock=_Clock(),
        sleep=_Clock().sleep,
    )

    assert found is frame


def test_a_stop_propagates_through_the_presence_probe() -> None:
    def stop() -> bool | None:
        raise RunInterrupted('stop requested')

    with pytest.raises(RunInterrupted):
        widget._read_widget_presence(stop, logging.getLogger(__name__))


def test_a_stop_propagates_through_the_home_key() -> None:
    class _StoppedKeys(_Device):
        def keyevent(self, key: str) -> None:
            raise RunInterrupted('stop requested')

    frame = _home_widget()
    controller = Controller.from_frame(_StoppedKeys(), frame, rng=random.Random(0))
    with pytest.raises(RunInterrupted):
        widget._home_widget(
            controller,
            _Capture((frame,)),
            timeout=1.0,
            interval=0.1,
            clock=_Clock(),
            sleep=_Clock().sleep,
            labels=[],
        )


def test_a_row_that_vanishes_during_the_balance_preread_is_reported(
    tmp_path: Path,
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = _boost_with_widget_row()
    entry = _entry(first, catalogue)
    page = _coin_page('260')
    found: ScrollResult[TextBox] = ScrollResult(
        outcome=ScrollOutcome.STABLE,
        target=None,
        frames=(page,),
        attempts=(),
    )
    wait = CoinPageWait(snapshot=page, classification=classify(page), history=(), timed_out=False)
    monkeypatch.setattr(widget_module, '_read_balance_and_row', lambda *_a, **_k: (260.0, found, True, wait))

    result = run_widget_task(
        Controller.from_frame(_Device(), first, rng=random.Random(0)),
        _Capture((page,)),
        corpus,
        _state(tmp_path),
        entry,
        navigate=_Routes(),
        snapshot=first,
        clock=_Clock(),
        sleep=_Clock().sleep,
    )

    assert result.outcome is WidgetOutcome.FAILED
    assert result.verification == 'surface_lost'
    assert 'row was not re-resolved' in result.detail
    assert result.taps == ()


def test_an_unsettled_return_spends_one_reload_before_judging(
    tmp_path: Path,
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page = _coin_page('261')
    home = _home_without_widget()
    calls: list[str] = []
    waits = iter(
        (
            CoinPageWait(snapshot=home, classification=classify(home), history=(), timed_out=True),
            CoinPageWait(snapshot=page, classification=classify(page), history=(), timed_out=False),
        ),
    )

    def route(*_args: Any, **_kwargs: Any) -> CoinPageWait:
        calls.append('route')
        return next(waits)

    monkeypatch.setattr(widget_module, '_return_to_coin_page', route)
    monkeypatch.setattr(
        widget_module,
        '_wait_for_balance',
        lambda *_a, **_k: (
            CoinPageWait(snapshot=home, classification=classify(home), history=(), timed_out=True),
            260.0,
        ),
    )
    monkeypatch.setattr(widget_module, '_remove_created_widget', lambda *_a, **_k: True)

    result, _device, _routes, state = _run(
        tmp_path,
        catalogue,
        corpus,
        (_widget_sheet(), _pin_dialog(), _app_page(), _home_widget(), _app_page()),
        probe=(False, True),
    )

    assert calls == ['route', 'route']
    assert result.outcome is WidgetOutcome.COMPLETED
    assert (result.balance_before, result.balance_after) == (260.0, 261.0)
    assert state.count('coins_widget') == 1


def test_a_trusted_balance_without_a_reopened_row_is_a_surface_failure(
    tmp_path: Path,
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
) -> None:
    first = _boost_with_widget_row()
    entry = _entry(first, catalogue)
    frames = (
        _coin_page('260'),
        _boost_without_widget('white'),
        *(_boost_without_widget('white' if i % 2 == 0 else '#d8d8d8') for i in range(20)),
    )
    result = run_widget_task(
        Controller.from_frame(_Device(), first, rng=random.Random(0)),
        _Capture(frames),
        corpus,
        _state(tmp_path),
        entry,
        navigate=_Routes(),
        snapshot=first,
        clock=_Clock(),
        sleep=_Clock().sleep,
    )

    assert result.outcome is WidgetOutcome.FAILED
    assert result.verification in {'surface_lost', 'surface_incomplete'}
