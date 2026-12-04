"""Issue #224: the restyled coin-page card is not a popup.

The 2026-12-04 layout fills the same bright inset rectangle the panel detector
uses for a dialog, but the coin page's header and anchored balance stay fully
visible above it. These tests replay the captured frame and the measured card
geometry, prove a real dimmed overlay is still POPUP, and drive an ambiguous
start-of-run frame through the bounded reset instead of a fatal
``popup_unclosable``.
"""

from __future__ import annotations

import json
import logging
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any, cast

import pytest
from PIL import Image, ImageDraw

from aliexpress_coins.control.popups import PopupCorpus, load_popup_corpus
from aliexpress_coins.perception import state as state_module
from aliexpress_coins.perception.coin_page import has_coin_page_chrome
from aliexpress_coins.perception.errors import StateTimeout
from aliexpress_coins.perception.geometry import DeviceGeometry
from aliexpress_coins.perception.snapshot import Snapshot, TextBox
from aliexpress_coins.perception.state import ScreenState, classify
from aliexpress_coins.runner import engine
from aliexpress_coins.runner.engine import _normalise_start, _reset_to_known_good, is_known_good_coins_page
from aliexpress_coins.runner.report import RunReport
from aliexpress_coins.runner.safety import AbortCode, RunAborted, ScreenReport
from aliexpress_coins.tasks.browse import ReturnResult
from aliexpress_coins.tasks.catalogue import TaskCatalogue, load_task_catalogue
from aliexpress_coins.tasks.surface import SurfaceRoute, classify_surface
from tests.test_runner_engine import CAPTURED_AT, _Capture, _context, _Navigate

ROOT = Path(__file__).resolve().parents[1]
POPUPS = ROOT / 'tests' / 'data' / 'popups'
CAPTURED = POPUPS / 'not_popup_coins_page_20261204.png'
CAPTURED_BOXES = POPUPS / 'not_popup_coins_page_20261204.json'
CATALOGUE_PATH = ROOT / 'specs' / 'tasks.yaml'
CORPUS_PATH = ROOT / 'specs' / 'popups.yaml'

# The measured 2026-12-04 card: inset from every edge and starting below the
# wallet band, exactly the geometry the panel detector used as popup evidence.
_CARD_RECT = (24, 669, 1164, 1748)


def _box(text: str, left: float, top: float, right: float, bottom: float) -> TextBox:
    return TextBox(
        text=text,
        box=((left, top), (right, top), (right, bottom), (left, bottom)),
        score=0.99,
    )


def _snapshot(image: Image.Image, boxes: tuple[TextBox, ...] = ()) -> Snapshot:
    return Snapshot(
        image=image,
        boxes=boxes,
        captured_at=CAPTURED_AT,
        geometry=DeviceGeometry.from_frame(image.width, image.height, density=240, sdk=35),
    )


def _quad(raw: list[Any]) -> tuple[tuple[float, float], tuple[float, float], tuple[float, float], tuple[float, float]]:
    points = [(float(point[0]), float(point[1])) for point in raw]
    if len(points) != 4:
        raise ValueError(f'an OCR quad needs four points, got {len(points)}')
    return points[0], points[1], points[2], points[3]


def _captured_frame() -> Snapshot:
    """Load the reviewed capture with its measured OCR sidecar."""
    payload = cast(dict[str, Any], json.loads(CAPTURED_BOXES.read_text(encoding='utf-8')))
    with Image.open(CAPTURED) as opened:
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


def _layout_image(
    *, background: int = 225, card: int = 251, rect: tuple[int, int, int, int] = _CARD_RECT
) -> Image.Image:
    image = Image.new('RGB', (1200, 2000), (background, background, background))
    ImageDraw.Draw(image).rectangle(rect, fill=(card, card, card))
    return image


def _page_chrome() -> tuple[TextBox, ...]:
    return (
        _box('5:02', 20, 6, 100, 34),
        _box('Coins', 522, 189, 670, 245),
        _box('303', 143, 306, 339, 406),
        _box('worth C$4.42', 38, 421, 362, 482),
        _box('Daily coins', 66, 704, 319, 762),
        _box('Enable notifications', 181, 1054, 432, 1099),
        _box('+5', 1015, 1054, 1077, 1099),
    )


@pytest.fixture(scope='module')
def catalogue() -> TaskCatalogue:
    return load_task_catalogue(CATALOGUE_PATH)


@pytest.fixture(scope='module')
def corpus() -> PopupCorpus:
    return load_popup_corpus(CORPUS_PATH)


def test_the_captured_20261204_layout_is_the_coin_page_not_a_popup() -> None:
    classification = classify(_captured_frame())

    assert classification.state is ScreenState.PAGE
    assert classification.evidence[0].signal == 'page_marker'
    assert 'coin page' in classification.evidence[0].detail


def test_a_bright_inset_card_with_visible_chrome_is_page_content() -> None:
    snapshot = _snapshot(_layout_image(), _page_chrome())

    analysis = state_module._analyse(snapshot)
    assert analysis.panel is not None, 'the measured card geometry must reproduce the panel detector'
    assert has_coin_page_chrome(snapshot)

    classification = classify(snapshot)

    assert classification.state is ScreenState.PAGE
    assert classification.evidence[0].signal == 'page_marker'


def test_a_dimmed_background_and_card_still_classifies_as_popup() -> None:
    snapshot = _snapshot(
        _layout_image(background=80, card=245, rect=(120, 640, 1080, 1640)),
        _page_chrome(),
    )

    analysis = state_module._analyse(snapshot)
    assert analysis.panel is not None
    assert analysis.scrim is not None

    classification = classify(snapshot)

    assert classification.state is ScreenState.POPUP
    assert classification.evidence[0].signal == 'popup_panel'


def test_a_card_that_reaches_into_the_chrome_band_is_overlay_evidence() -> None:
    snapshot = _snapshot(_layout_image(rect=(24, 580, 1164, 1748)))

    assert state_module._analyse(snapshot).panel is not None
    assert not has_coin_page_chrome(snapshot)

    classification = classify(snapshot)

    assert classification.state is ScreenState.POPUP
    assert classification.evidence[0].signal == 'popup_panel'


def test_a_modal_affordance_inside_the_card_is_overlay_evidence() -> None:
    snapshot = _snapshot(_layout_image(), (_box('Not now', 500, 1200, 700, 1260),))

    assert state_module._analyse(snapshot).panel is not None
    assert not has_coin_page_chrome(snapshot)

    classification = classify(snapshot)

    assert classification.state is ScreenState.POPUP
    assert classification.evidence[0].signal == 'popup_panel'


def test_the_legacy_redeem_row_counts_as_coin_page_chrome() -> None:
    snapshot = _snapshot(
        Image.new('RGB', (1200, 2000), 'white'),
        (
            _box('Coins', 522, 189, 670, 245),
            _box('Coins credits to redeem', 41, 517, 440, 569),
        ),
    )

    assert has_coin_page_chrome(snapshot)


def test_an_ambiguous_panel_at_start_normalises_and_re_reads_instead_of_aborting(
    tmp_path: Path,
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # A panel with no header/balance, no scrim and no affordance is ambiguous:
    # the safe action is to re-enter the coins page, not to call it POPUP and
    # abort when its dismissal finds no corpus family.
    ambiguous = _snapshot(
        _layout_image(),
        (
            _box('Daily coins', 66, 704, 319, 762),
            _box('Enable notifications', 181, 1054, 432, 1099),
        ),
    )
    good = _captured_frame()
    assert classify(ambiguous).state is ScreenState.UNKNOWN
    context = _context(
        tmp_path,
        capture=_Capture(ambiguous, ambiguous, good),
        catalogue=catalogue,
        corpus=corpus,
    )
    controller = context.controller
    assert controller is not None
    report = RunReport(context.config.runs_dir, '20261204T212006Z', budget_seconds=60.0, started_at=CAPTURED_AT)

    with caplog.at_level(logging.INFO):
        returned = _normalise_start(
            context,
            controller,
            report,
            ambiguous,
            logging.getLogger('test.issue224'),
        )

    assert returned is good
    assert cast(_Navigate, context.navigate).routes == [SurfaceRoute.SHORTCUT]
    assert report.recoveries[0].scope == 'start'
    assert report.recoveries[0].outcome == 'recovered'


def test_a_coin_page_shaped_but_unsettled_start_frame_is_reentered(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
) -> None:
    good = _captured_frame()
    unsettled = replace(good, boxes=(*good.boxes, _box('404 Page', 20, 20, 300, 100)))
    assert classify_surface(unsettled) in engine.KNOWN_GOOD_SURFACES
    assert not is_known_good_coins_page(unsettled)

    calls: list[bool] = []

    def fake_return(*_args: object, **kwargs: object) -> ReturnResult:
        force = bool(kwargs.get('force_reentry', False))
        calls.append(force)
        if force:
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
            snapshot=unsettled,
        )

    monkeypatch.setattr(engine, 'return_to_coins_page', fake_return)
    context = _context(
        tmp_path,
        capture=_Capture(unsettled, good),
        catalogue=catalogue,
        corpus=corpus,
    )
    controller = context.controller
    assert controller is not None

    reset = _reset_to_known_good(context, controller, trigger='start_of_run:inline_summary')

    assert calls == [False, True]
    assert reset.recovered is True
    assert reset.snapshot is good
    assert reset.attempts == 1


def test_a_forced_reentry_that_times_out_falls_back_to_the_page_wait(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
) -> None:
    good = _captured_frame()
    unsettled = replace(good, boxes=(*good.boxes, _box('404 Page', 20, 20, 300, 100)))
    calls: list[bool] = []

    def fake_return(*_args: object, **kwargs: object) -> ReturnResult:
        force = bool(kwargs.get('force_reentry', False))
        calls.append(force)
        if force:
            raise StateTimeout('the forced re-entry did not settle')
        return ReturnResult(
            returned=True,
            reentered=False,
            attempts=0,
            route=SurfaceRoute.SHORTCUT,
            elapsed=1.0,
            snapshot=unsettled,
        )

    monkeypatch.setattr(engine, 'return_to_coins_page', fake_return)
    context = _context(tmp_path, capture=_Capture(good), catalogue=catalogue, corpus=corpus)
    controller = context.controller
    assert controller is not None

    reset = _reset_to_known_good(context, controller, trigger='start_of_run:inline_summary')

    assert calls == [False, True]
    assert reset.recovered is True
    assert reset.snapshot is good


def test_a_forced_reentry_abort_is_not_swallowed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
) -> None:
    good = _captured_frame()
    unsettled = replace(good, boxes=(*good.boxes, _box('404 Page', 20, 20, 300, 100)))
    calls: list[bool] = []
    abort = RunAborted(
        code=AbortCode.DANGEROUS_CONTROL,
        reason='a dangerous control appeared during re-entry',
        screen=ScreenReport(
            state='page',
            surface='inline_summary',
            labels=('Buy now',),
            fingerprint='page/inline_summary/test',
        ),
    )

    def fake_return(*_args: object, **kwargs: object) -> ReturnResult:
        force = bool(kwargs.get('force_reentry', False))
        calls.append(force)
        if force:
            raise abort
        return ReturnResult(
            returned=True,
            reentered=False,
            attempts=0,
            route=SurfaceRoute.SHORTCUT,
            elapsed=1.0,
            snapshot=unsettled,
        )

    monkeypatch.setattr(engine, 'return_to_coins_page', fake_return)
    context = _context(tmp_path, capture=_Capture(good), catalogue=catalogue, corpus=corpus)
    controller = context.controller
    assert controller is not None

    with pytest.raises(RunAborted) as raised:
        _reset_to_known_good(context, controller, trigger='start_of_run:inline_summary')

    assert raised.value is abort
    assert calls == [False, True]


def test_enable_notifications_is_the_notifications_family(catalogue: TaskCatalogue) -> None:
    decision = catalogue.decide('Enable notifications')

    assert decision.allowed
    assert decision.spec is not None
    assert decision.spec.key == 'notifications'
    assert decision.matched_pattern == 'Enable notifications'
