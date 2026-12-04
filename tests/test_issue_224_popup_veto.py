"""Issue #224: the restyled earn-page card is page content, not a popup.

The 2026-12-04 layout draws the `Daily coins` card as a large bright panel inset
from every edge. The panel detector used to call that a modal and abort the run
before a roster existed. These tests use the captured frame (masked and pinned in
the popup corpus as a negative sample) and keep the genuine overlay case alive:
a dimmed background with a card still classifies as POPUP.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from pathlib import Path
from typing import Any, cast

import pytest
from PIL import Image, ImageDraw

from aliexpress_coins.control.popups import PopupCorpus, load_popup_corpus
from aliexpress_coins.perception import state as state_module
from aliexpress_coins.perception.coin_page import has_coin_page_chrome
from aliexpress_coins.perception.errors import SnapshotError, StateTimeout
from aliexpress_coins.perception.geometry import DeviceGeometry
from aliexpress_coins.perception.snapshot import Snapshot, TextBox
from aliexpress_coins.perception.state import ScreenState, classify
from aliexpress_coins.runner import engine
from aliexpress_coins.runner.errors import RunInterrupted
from aliexpress_coins.runner.report import RunReport
from aliexpress_coins.tasks.browse import ReturnResult
from aliexpress_coins.tasks.catalogue import TaskCatalogue, load_task_catalogue
from aliexpress_coins.tasks.surface import Surface, SurfaceRoute, classify_surface, is_coin_page
from tests.test_runner_engine import (
    CAPTURED_AT,
    _boost_frame,
    _Capture,
    _coin_frame,
    _coin_popup_frame,
    _context,
)

ROOT = Path(__file__).resolve().parents[1]
STATES = ROOT / 'tests' / 'data' / 'states'
POPUPS = ROOT / 'tests' / 'data' / 'popups'
CATALOGUE_PATH = ROOT / 'specs' / 'tasks.yaml'
CORPUS_PATH = ROOT / 'specs' / 'popups.yaml'
NEW_FRAME = POPUPS / 'not_popup_coins_page_20261204.png'
NEW_BOXES = POPUPS / 'not_popup_coins_page_20261204.json'


def _quad(raw: list[Any]) -> tuple[tuple[float, float], tuple[float, float], tuple[float, float], tuple[float, float]]:
    points = [(float(point[0]), float(point[1])) for point in raw]
    if len(points) != 4:
        raise ValueError(f'an OCR quad needs four points, got {len(points)}')
    return points[0], points[1], points[2], points[3]


def _json_frame(image_path: Path, box_path: Path) -> Snapshot:
    payload = cast(dict[str, Any], json.loads(box_path.read_text(encoding='utf-8')))
    with Image.open(image_path) as opened:
        image = opened.convert('RGB')
    boxes = tuple(
        TextBox(
            text=cast(str, raw['text']),
            box=_quad(cast(list[Any], raw['box'])),
            score=float(raw['score']),
        )
        for raw in cast(list[dict[str, Any]], payload['boxes'])
    )
    return Snapshot(
        image=image,
        boxes=boxes,
        captured_at=datetime.fromisoformat(cast(str, payload['captured_at'])),
        geometry=DeviceGeometry.from_frame(image.width, image.height, density=240, sdk=35),
    )


@pytest.fixture(scope='module')
def new_frame() -> Snapshot:
    return _json_frame(NEW_FRAME, NEW_BOXES)


@pytest.fixture(scope='module')
def catalogue() -> TaskCatalogue:
    return load_task_catalogue(CATALOGUE_PATH)


@pytest.fixture(scope='module')
def corpus() -> PopupCorpus:
    return load_popup_corpus(CORPUS_PATH)


def test_the_restyled_earn_page_is_page_content_not_a_popup(new_frame: Snapshot) -> None:
    analysis = state_module._analyse(new_frame)
    assert analysis.panel is not None
    assert analysis.panel.area_fraction >= state_module._PANEL_MIN_AREA_FRACTION
    assert has_coin_page_chrome(new_frame)
    assert is_coin_page(new_frame)

    classification = classify(new_frame)

    assert classification.state is ScreenState.PAGE, classification.describe()
    assert classification.evidence[0].signal == 'page_marker'
    assert classify_surface(new_frame) is Surface.INLINE_SUMMARY


def test_the_captured_frame_is_pinned_in_the_popup_corpus_as_a_negative(corpus: PopupCorpus) -> None:
    sample = next(item for item in corpus.not_popups if item.name == 'coins_page_20261204_restyled')

    assert sample.fixture == NEW_FRAME.resolve()
    assert sample.observed_at.width == 1200
    assert sample.observed_at.height == 2000
    assert 'page content' in sample.why


def _panel_frame(
    *,
    top: int,
    label: str | None = None,
    label_top: float = 900.0,
    background: int = 180,
) -> Snapshot:
    image = Image.new('RGB', (1200, 2000), (background, background, background))
    ImageDraw.Draw(image).rectangle((150, top, 1050, 1600), fill=(250, 250, 250))
    boxes: tuple[TextBox, ...] = ()
    if label is not None:
        boxes = (
            TextBox(
                text=label,
                box=((500.0, label_top), (700.0, label_top), (700.0, label_top + 60.0), (500.0, label_top + 60.0)),
                score=0.99,
            ),
        )
    return Snapshot(
        image=image,
        boxes=boxes,
        captured_at=CAPTURED_AT,
        geometry=DeviceGeometry.from_frame(1200, 2000, density=240, sdk=35),
    )


def test_a_card_that_occludes_the_chrome_band_is_overlay_evidence() -> None:
    classification = classify(_panel_frame(top=180))

    assert classification.state is ScreenState.POPUP, classification.describe()
    assert classification.evidence[0].signal == 'popup_panel'


def test_a_modal_affordance_inside_the_card_is_overlay_evidence() -> None:
    classification = classify(_panel_frame(top=700, label='Later'))

    assert classification.state is ScreenState.POPUP, classification.describe()
    assert classification.evidence[0].signal == 'popup_panel'


def test_a_lone_card_below_the_chrome_band_is_not_a_popup() -> None:
    classification = classify(_panel_frame(top=700))

    assert classification.state is not ScreenState.POPUP, classification.describe()


def test_a_dismiss_word_outside_the_card_is_not_overlay_evidence() -> None:
    classification = classify(_panel_frame(top=700, label='Later', label_top=1750.0))

    assert classification.state is not ScreenState.POPUP, classification.describe()


def test_a_genuine_dimmed_overlay_with_a_card_is_still_a_popup() -> None:
    image = Image.new('RGB', (1200, 2000), (70, 70, 70))
    ImageDraw.Draw(image).rectangle((150, 500, 1050, 1500), fill=(250, 250, 250))
    snapshot = Snapshot(
        image=image,
        boxes=(),
        captured_at=CAPTURED_AT,
        geometry=DeviceGeometry.from_frame(1200, 2000, density=240, sdk=35),
    )

    classification = classify(snapshot)

    assert classification.state is ScreenState.POPUP, classification.describe()
    assert {item.signal for item in classification.evidence} & {'popup_panel', 'dimmed_scrim'}


def test_the_legacy_wallet_row_also_vetoes_a_false_panel() -> None:
    legacy = Snapshot(
        image=Image.new('RGB', (1200, 2000), (200, 200, 200)),
        boxes=(
            TextBox(
                text='Coins',
                box=((500.0, 180.0), (700.0, 180.0), (700.0, 250.0), (500.0, 250.0)),
                score=0.99,
            ),
            TextBox(
                text='Coins credits to redeem',
                box=((40.0, 330.0), (700.0, 330.0), (700.0, 390.0), (40.0, 390.0)),
                score=0.99,
            ),
        ),
        captured_at=CAPTURED_AT,
        geometry=DeviceGeometry.from_frame(1200, 2000, density=240, sdk=35),
    )

    assert has_coin_page_chrome(legacy)


def test_an_ambiguous_start_of_run_frame_reenters_and_rereads_instead_of_aborting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
) -> None:
    ambiguous = _coin_popup_frame()
    good = _coin_frame()
    context = _context(
        tmp_path,
        capture=_Capture(good),
        catalogue=catalogue,
        corpus=corpus,
    )
    controller = context.controller
    assert controller is not None
    report = RunReport(context.config.runs_dir, '20261204T212006Z', budget_seconds=60.0, started_at=CAPTURED_AT)
    calls: list[bool] = []

    def fake_return(*args: Any, **kwargs: Any) -> ReturnResult:
        del args
        forced = bool(kwargs.get('force_reentry'))
        calls.append(forced)
        if forced:
            return ReturnResult(
                returned=True,
                reentered=True,
                attempts=1,
                route=SurfaceRoute.SHORTCUT,
                elapsed=1.0,
                snapshot=good,
            )
        return ReturnResult(
            returned=True,
            reentered=False,
            attempts=0,
            route=SurfaceRoute.SHORTCUT,
            elapsed=1.0,
            snapshot=ambiguous,
        )

    monkeypatch.setattr(engine, 'return_to_coins_page', fake_return)

    returned = engine._normalise_start(
        context,
        controller,
        report,
        ambiguous,
        logging.getLogger('test.issue224'),
    )

    assert returned is good
    assert calls == [False, True]
    assert report.recoveries[-1].scope == 'start'
    assert report.recoveries[-1].outcome == 'recovered'
    assert engine.is_known_good_coins_page(returned)


def _returning_then_raising(error: Exception) -> Any:
    def fake_return(*args: Any, **kwargs: Any) -> ReturnResult:
        del args
        if kwargs.get('force_reentry'):
            raise error
        return ReturnResult(
            returned=True,
            reentered=False,
            attempts=0,
            route=SurfaceRoute.SHORTCUT,
            elapsed=1.0,
            snapshot=_coin_popup_frame(),
        )

    return fake_return


def test_a_forced_reentry_error_is_named_not_raised(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
) -> None:
    context = _context(tmp_path, capture=_Capture(_boost_frame('coins_quiz')), catalogue=catalogue, corpus=corpus)
    controller = context.controller
    assert controller is not None
    monkeypatch.setattr(engine, 'return_to_coins_page', _returning_then_raising(StateTimeout('route stalled')))

    reset = engine._reset_to_known_good(context, controller, trigger='test')

    assert reset.recovered is False
    assert 'StateTimeout: route stalled' in reset.detail


def test_a_stop_during_forced_reentry_is_re_raised(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
) -> None:
    context = _context(tmp_path, capture=_Capture(_coin_frame()), catalogue=catalogue, corpus=corpus)
    controller = context.controller
    assert controller is not None
    monkeypatch.setattr(engine, 'return_to_coins_page', _returning_then_raising(RunInterrupted('stop')))

    with pytest.raises(RunInterrupted, match='stop'):
        engine._reset_to_known_good(context, controller, trigger='test')


def test_an_abort_class_during_forced_reentry_keeps_its_named_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
) -> None:
    context = _context(tmp_path, capture=_Capture(_coin_frame()), catalogue=catalogue, corpus=corpus)
    controller = context.controller
    assert controller is not None
    monkeypatch.setattr(engine, 'return_to_coins_page', _returning_then_raising(SnapshotError('offline')))

    with pytest.raises(SnapshotError, match='offline'):
        engine._reset_to_known_good(context, controller, trigger='test')


def test_enable_notifications_is_the_notifications_family(catalogue: TaskCatalogue) -> None:
    decision = catalogue.decide('Enable notifications')

    assert decision.allowed
    assert decision.spec is not None
    assert decision.spec.key == 'notifications'
    assert decision.spec.category.value == 'notification'
