"""Issue #215: the coin page is structural, not a rotating promo row.

The 2026-12-04 layout dropped ``Coins credits to redeem``. These tests replay the
captured frame through the real classifier, reader and start normalisation, and
pin the negative cases a widened identity could otherwise swallow. The fixture
PNG is masked; the JSON sidecar carries the measured OCR polygons with only the
balance numeral replaced by the equal-width placeholder ``888``.
"""

from __future__ import annotations

import json
import logging
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any, cast

import pytest
from PIL import Image

from aliexpress_coins.control.popups import PopupCorpus, load_popup_corpus
from aliexpress_coins.perception.coin_page import find_balance_number, has_coin_page_structure
from aliexpress_coins.perception.geometry import DeviceGeometry
from aliexpress_coins.perception.layout import Row
from aliexpress_coins.perception.ocr import RapidOcrEngine
from aliexpress_coins.perception.snapshot import Snapshot, TextBox
from aliexpress_coins.perception.state import ScreenState, classify
from aliexpress_coins.runner import engine
from aliexpress_coins.runner.engine import _normalise_start, is_known_good_coins_page
from aliexpress_coins.runner.report import RunReport
from aliexpress_coins.tasks.catalogue import TaskCatalogue, load_task_catalogue
from aliexpress_coins.tasks.signin import read_balance, read_coin_balance
from aliexpress_coins.tasks.surface import (
    Surface,
    _row_has_readable_title,
    classify_surface,
    is_boost_page,
    is_coin_page,
    is_inline_summary,
    is_product_detail,
    is_task_surface,
)
from tests.support.frames import load_frame
from tests.test_runner_engine import CAPTURED_AT, _Capture, _context

ROOT = Path(__file__).resolve().parents[1]
STATES = ROOT / 'tests' / 'data' / 'states'
FLOWS = ROOT / 'tests' / 'data' / 'flows'
CATALOGUE_PATH = ROOT / 'specs' / 'tasks.yaml'
CORPUS_PATH = ROOT / 'specs' / 'popups.yaml'
NEW_FRAME = STATES / 'coins_page_20261204.png'
NEW_BOXES = STATES / 'coins_page_20261204.json'
OLD_FRAME = STATES / 'coins.png'
PLACEHOLDER_BALANCE = 888.0


def _box(text: str, left: float, top: float, right: float, bottom: float) -> TextBox:
    return TextBox(
        text=text,
        box=((left, top), (right, top), (right, bottom), (left, bottom)),
        score=0.99,
    )


def _quad(raw: list[Any]) -> tuple[tuple[float, float], tuple[float, float], tuple[float, float], tuple[float, float]]:
    points = [(float(point[0]), float(point[1])) for point in raw]
    if len(points) != 4:
        raise ValueError(f'an OCR quad needs four points, got {len(points)}')
    return points[0], points[1], points[2], points[3]


def _json_frame(image_path: Path, box_path: Path) -> Snapshot:
    """Load a captured frame with its measured OCR sidecar, not a fresh OCR pass."""
    payload = cast(dict[str, Any], json.loads(box_path.read_text(encoding='utf-8')))
    with Image.open(image_path) as opened:
        image = opened.convert('RGB')
    geometry = DeviceGeometry.from_frame(image.width, image.height, density=240, sdk=35)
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
        geometry=geometry,
    )


@pytest.fixture(scope='module')
def new_frame() -> Snapshot:
    return _json_frame(NEW_FRAME, NEW_BOXES)


@pytest.fixture(scope='module')
def old_frame() -> Snapshot:
    return load_frame(OLD_FRAME, ocr=RapidOcrEngine())


@pytest.fixture(scope='module')
def catalogue() -> TaskCatalogue:
    return load_task_catalogue(CATALOGUE_PATH)


@pytest.fixture(scope='module')
def corpus() -> PopupCorpus:
    return load_popup_corpus(CORPUS_PATH)


def test_the_20261204_layout_is_the_coin_page_and_reads_its_wallet_balance(new_frame: Snapshot) -> None:
    assert is_coin_page(new_frame)
    assert classify_surface(new_frame) is Surface.INLINE_SUMMARY
    assert classify(new_frame).state is ScreenState.PAGE
    assert find_balance_number(new_frame) == PLACEHOLDER_BALANCE
    assert read_coin_balance(new_frame) == PLACEHOLDER_BALANCE
    assert read_balance(new_frame).claim_value == PLACEHOLDER_BALANCE


@pytest.mark.slow
def test_the_old_redeem_layout_is_still_the_coin_page(old_frame: Snapshot) -> None:
    assert is_coin_page(old_frame)
    assert classify_surface(old_frame) is Surface.ROWS_PRESENT
    assert is_task_surface(old_frame)
    assert not is_inline_summary(old_frame)


def test_the_20261204_frame_is_an_entry_point_not_a_dispatchable_roster(new_frame: Snapshot) -> None:
    assert is_inline_summary(new_frame)
    assert not is_task_surface(new_frame)


@pytest.mark.slow
def test_a_frame_with_a_real_go_row_is_still_a_dispatchable_roster(old_frame: Snapshot) -> None:
    assert not is_inline_summary(old_frame)
    assert is_task_surface(old_frame)


@pytest.mark.slow
def test_a_mixed_actionless_row_above_a_real_go_is_still_a_roster(old_frame: Snapshot) -> None:
    first_go = next(box for box in old_frame.boxes if box.text == 'GO')
    mixed = replace(old_frame, boxes=tuple(box for box in old_frame.boxes if box is not first_go))

    assert not is_inline_summary(mixed)
    assert is_task_surface(mixed)


def test_a_split_catalogued_title_is_still_an_entry_point(old_frame: Snapshot) -> None:
    summary = replace(
        old_frame,
        boxes=(
            _box('Coins', 100, 200, 300, 260),
            _box('Coins credits to redeem', 100, 330, 700, 380),
            _box('Daily coins', 100, 560, 500, 610),
            _box('Check in to win Shopping', 100, 700, 500, 750),
            _box('credits', 520, 700, 650, 750),
            _box('0/1', 900, 700, 980, 750),
        ),
    )

    assert is_inline_summary(summary)
    assert not is_task_surface(summary)


@pytest.mark.slow
def test_an_all_claimed_coin_page_is_a_closed_claimed_roster(old_frame: Snapshot) -> None:
    claimed = replace(
        old_frame,
        boxes=tuple(
            replace(box, text='✓')
            if box.text in {'GO', 'Collect'}
            else replace(box, text='6/6')
            if box.text == '0/6'
            else replace(box, text='2/2')
            if box.text == '0/2'
            else box
            for box in old_frame.boxes
        ),
    )

    assert not is_inline_summary(claimed)
    assert classify_surface(claimed) is Surface.ROWS_PRESENT
    assert is_task_surface(claimed)


def test_a_loading_frame_with_coins_and_no_balance_is_not_the_coin_page() -> None:
    skeleton = load_frame(STATES / 'skeleton.png')
    loading = replace(
        skeleton,
        boxes=(
            _box('Coins', 521, 189, 670, 245),
            _box('Daily coins', 66, 704, 319, 762),
        ),
    )

    assert not is_coin_page(loading)
    assert classify_surface(loading) is not Surface.ROWS_PRESENT
    assert classify_surface(loading) is not Surface.ROWS_ABSENT
    assert classify_surface(loading) is not Surface.INLINE_SUMMARY


def test_a_bare_numeral_without_the_worth_anchor_is_not_a_balance(new_frame: Snapshot) -> None:
    unanchored = replace(new_frame, boxes=tuple(box for box in new_frame.boxes if box.text != 'worth C$0.00'))

    assert not is_coin_page(unanchored)
    assert find_balance_number(unanchored) is None
    assert read_coin_balance(unanchored) is None


def test_a_worth_line_beside_the_numeral_does_not_anchor_it(new_frame: Snapshot) -> None:
    shifted = replace(
        new_frame,
        boxes=tuple(
            _box('worth C$0.00', 800, 421, 1100, 482) if box.text == 'worth C$0.00' else box for box in new_frame.boxes
        ),
    )

    assert find_balance_number(shifted) is None
    assert read_coin_balance(shifted) is None


def test_a_low_confidence_numeral_is_never_read_as_a_balance(new_frame: Snapshot) -> None:
    low_score = TextBox(
        text='999',
        box=((700.0, 200.0), (900.0, 200.0), (900.0, 260.0), (700.0, 260.0)),
        score=0.1,
    )
    noisy = replace(new_frame, boxes=(low_score, *new_frame.boxes))

    assert find_balance_number(noisy) == PLACEHOLDER_BALANCE


def test_a_non_coin_frame_with_a_worth_line_has_no_balance(new_frame: Snapshot) -> None:
    product = replace(
        new_frame,
        boxes=(
            _box('5', 143, 306, 339, 406),
            _box('worth C$19.99', 38, 421, 362, 482),
            _box('Add to cart', 100, 1800, 400, 1860),
        ),
    )

    assert not is_coin_page(product)
    assert find_balance_number(product) is None
    assert read_coin_balance(product) is None


def test_a_boost_sheet_over_the_page_is_not_the_coin_page(new_frame: Snapshot) -> None:
    covered = replace(new_frame, boxes=(*new_frame.boxes, _box('Earn more coins', 100, 450, 700, 540)))

    assert is_boost_page(covered)
    assert not is_coin_page(covered)
    assert classify_surface(covered) is Surface.BOOST_PAGE


@pytest.mark.slow
def test_a_product_page_carrying_full_coin_page_copy_is_not_the_coin_page() -> None:
    product = load_frame(FLOWS / 'surprise_items_item_detail.png', ocr=RapidOcrEngine())
    with_copy = replace(
        product,
        boxes=(
            *product.boxes,
            _box('Coins', 100, 200, 300, 260),
            _box('Daily coins', 100, 500, 500, 560),
            _box('5', 100, 320, 180, 380),
            _box('worth C$19.99', 100, 400, 400, 450),
        ),
    )

    assert has_coin_page_structure(with_copy)
    assert is_product_detail(with_copy)
    assert not is_coin_page(with_copy)
    assert find_balance_number(with_copy) is None
    assert read_coin_balance(with_copy) is None
    assert classify_surface(with_copy) is Surface.PRODUCT_DETAIL


@pytest.mark.slow
def test_the_account_card_is_not_the_coin_page() -> None:
    account = load_frame(STATES / 'account.png', ocr=RapidOcrEngine())

    assert not is_coin_page(account)
    assert classify_surface(account) not in (
        Surface.ROWS_PRESENT,
        Surface.ROWS_ABSENT,
        Surface.INLINE_SUMMARY,
    )


def test_the_engine_and_surface_share_one_coin_page_predicate(
    new_frame: Snapshot,
    old_frame: Snapshot,
) -> None:
    boost = replace(new_frame, boxes=(*new_frame.boxes, _box('Earn more coins', 100, 450, 700, 540)))
    product = replace(
        new_frame,
        boxes=(
            *new_frame.boxes,
            _box('Add to cart', 100, 1800, 400, 1860),
            _box('Buy now', 500, 1800, 800, 1860),
        ),
    )

    for frame in (new_frame, old_frame, boost, product):
        assert engine._on_coin_page(frame) is is_coin_page(frame)
    assert not is_coin_page(product)
    assert not engine._on_coin_page(product)


def test_progress_badges_and_reward_pills_are_never_row_titles() -> None:
    action = _box('GO', 980, 1200, 1060, 1260)
    row = Row(
        (
            _box('0/2', 500, 100, 580, 140),
            _box('+1', 700, 100, 760, 140),
            _box('Take the coins quiz', 100, 140, 600, 180),
            action,
        ),
    )

    assert _row_has_readable_title(row, action)


def test_start_normalisation_accepts_the_20261204_frame(
    new_frame: Snapshot,
    tmp_path: Path,
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
    caplog: pytest.LogCaptureFixture,
) -> None:
    context = _context(
        tmp_path,
        capture=_Capture(new_frame),
        catalogue=catalogue,
        corpus=corpus,
    )
    controller = context.controller
    assert controller is not None
    report = RunReport(context.config.runs_dir, '20261204T100114Z', budget_seconds=60.0, started_at=CAPTURED_AT)

    assert is_known_good_coins_page(new_frame)
    assert report.recoveries == []
    with caplog.at_level(logging.INFO):
        returned = _normalise_start(
            context,
            controller,
            report,
            new_frame,
            logging.getLogger('test.issue215'),
        )

    assert returned is new_frame
    assert report.recoveries == []
    assert read_coin_balance(returned) == PLACEHOLDER_BALANCE
