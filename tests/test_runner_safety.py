"""The three structural abort conditions (issue #20).

Frames are hand-built from the measured geometry; the safety guard is the real
one and no test reaches a device. The guard is also given a fake capture seam to
prove every frame is inspected exactly once.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest
from PIL import Image

from aliexpress_coins.perception.geometry import DeviceGeometry
from aliexpress_coins.perception.ocr import RapidOcrEngine
from aliexpress_coins.perception.snapshot import Snapshot, TextBox
from aliexpress_coins.perception.state import Classification, ScreenState, classify
from aliexpress_coins.runner import safety
from aliexpress_coins.runner.failures import FailureCode
from aliexpress_coins.runner.safety import (
    AbortCode,
    RunAborted,
    SafetyGuard,
    find_dangerous_controls,
)
from aliexpress_coins.tasks.catalogue import TaskCatalogue, load_task_catalogue
from aliexpress_coins.tasks.surface import Surface

ROOT = Path(__file__).resolve().parents[1]
CATALOGUE: TaskCatalogue = load_task_catalogue(ROOT / 'specs' / 'tasks.yaml')
CAPTURED_AT = datetime(2026, 11, 22, 3, 30, tzinfo=UTC)


def _box(text: str, left: float, top: float, right: float, bottom: float) -> TextBox:
    return TextBox(
        text=text,
        box=((left, top), (right, top), (right, bottom), (left, bottom)),
        score=0.99,
    )


def _snapshot(*boxes: TextBox, size: tuple[int, int] = (1200, 2000)) -> Snapshot:
    return Snapshot(
        image=Image.new('RGB', size, 'white'),
        boxes=boxes,
        captured_at=CAPTURED_AT,
        geometry=DeviceGeometry.from_frame(*size, density=240, sdk=35),
    )


def _unknown(label: str = 'Mystery panel') -> Snapshot:
    boxes = [
        _box(f'{label} {index}', 60 + (index % 3) * 380, 300 + index * 90, 400 + (index % 3) * 380, 370 + index * 90)
        for index in range(8)
    ]
    return _snapshot(*boxes)


def _coins(balance: str) -> Snapshot:
    return _snapshot(
        _box('Coins', 100, 220, 300, 280),
        _box('Coins credits to redeem', 100, 330, 700, 380),
        _box('Daily coins', 100, 560, 500, 610),
        _box(balance, 100, 400, 260, 460),
        _box('worth C$0.40', 100, 470, 360, 520),
    )


def _danger(label: str = 'Buy now') -> Snapshot:
    return _snapshot(
        _box('Wireless Earbuds', 60, 300, 600, 350),
        _box(label, 400, 1800, 700, 1860),
    )


def _quiz_with_offer_copy() -> Snapshot:
    """The 2026-11-23 quiz frame that tripped the guard (issue #92).

    The labels are the recorded ``abort.screen.labels`` from run
    ``20261123T182244Z``; their boxes follow the measured geometry of the
    reviewed four-option quiz fixture. The offer sentence spans a full answer
    line, which is exactly what the old substring match mistook for a control.
    """
    return _snapshot(
        _box('1:23', 19, 5, 71, 34),
        _box('Coins quiz', 55, 329, 433, 424),
        _box('Answer quiz questions for', 60, 436, 608, 487),
        _box('more coins!', 60, 490, 309, 533),
        _box('Q : Which statements about coins credits', 70, 783, 1130, 846),
        _box('are correct?', 441, 855, 757, 910),
        _box('Coins credits are an extra benefit', 193, 979, 1006, 1048),
        _box('during the Black Friday event', 170, 1041, 1031, 1103),
        _box('Can be applied directly at Checkout', 197, 1165, 1004, 1218),
        _box('with no minimum spend', 202, 1219, 997, 1283),
        _box('Can be combined with other', 236, 1344, 964, 1398),
        _box('discounts and coins', 419, 1403, 780, 1462),
        _box('All of the above', 420, 1552, 779, 1605),
        _box('23', 370, 1935, 414, 1980),
    )


def _guard() -> SafetyGuard:
    return SafetyGuard(catalogue=CATALOGUE)


def test_the_same_unexpected_screen_aborts_on_the_third_frame() -> None:
    guard = _guard()
    frame = _unknown()

    guard.inspect(frame)
    guard.inspect(frame)
    assert guard.streak == 2
    with pytest.raises(RunAborted) as raised:
        guard.inspect(frame)

    assert raised.value.code is AbortCode.UNEXPECTED_SCREEN
    assert raised.value.failure.code is FailureCode.UNEXPECTED_SCREEN
    assert '3 times' in raised.value.reason
    assert raised.value.screen.labels
    assert guard.last_screen is raised.value.screen


def test_a_known_screen_resets_the_unexpected_streak() -> None:
    guard = _guard()
    unknown = _unknown()

    guard.inspect(unknown)
    guard.inspect(unknown)
    guard.inspect(_coins('40'))
    guard.inspect(unknown)
    guard.inspect(unknown)

    assert guard.streak == 2


def test_three_different_unexpected_screens_do_not_abort() -> None:
    guard = _guard()

    guard.inspect(_unknown('First'))
    guard.inspect(_unknown('Second'))
    guard.inspect(_unknown('Third'))

    assert guard.streak == 1


def test_ocr_jitter_on_the_same_unexpected_screen_keeps_the_streak() -> None:
    guard = _guard()

    guard.inspect(_unknown('Mystery panel'))
    guard.inspect(_unknown('Mystery pane1'))
    with pytest.raises(RunAborted) as raised:
        guard.inspect(_unknown('Mystery panel'))

    assert raised.value.code is AbortCode.UNEXPECTED_SCREEN


def test_different_screens_with_the_same_initials_do_not_merge() -> None:
    guard = _guard()

    guard.inspect(_unknown('Alpha'))
    guard.inspect(_unknown('April'))
    guard.inspect(_unknown('Alpha'))

    assert guard.streak == 1


def test_the_same_unexpected_screen_counts_inside_a_task() -> None:
    guard = _guard()

    def inspect_three() -> None:
        with guard.task('stuck executor'):
            guard.inspect(_unknown())
            guard.inspect(_unknown())
            guard.inspect(_unknown())

    with pytest.raises(RunAborted) as raised:
        inspect_three()

    assert raised.value.code is AbortCode.UNEXPECTED_SCREEN
    assert 'stuck executor' not in raised.value.reason


def test_a_non_app_clock_surface_is_left_to_route_recovery_not_the_unexpected_streak() -> None:
    frame = _snapshot(
        _box('3:36', 20, 5, 100, 35),
        _box('0', 1120, 5, 1160, 35),
        _box('日', 500, 700, 560, 760),
        _box('24', 580, 700, 640, 760),
    )
    guard = _guard()

    for _ in range(3):
        guard.inspect(frame)
    with guard.task('browse'):
        for _ in range(3):
            guard.inspect(frame)

    assert guard.streak == 0
    assert guard.last_screen is not None
    assert guard.last_screen.surface == Surface.NON_APP.value


def test_a_blank_loading_webview_does_not_count_as_a_stuck_task_screen() -> None:
    guard = _guard()
    blank = _snapshot()

    with guard.task('browse'):
        guard.inspect(blank)
        guard.inspect(blank)
        guard.inspect(blank)


def test_an_empty_boost_page_does_not_count_as_a_stuck_task_screen() -> None:
    guard = _guard()
    empty = _snapshot(
        _box('Coins boost', 100, 100, 500, 150),
        _box("There's nothing here yet", 100, 300, 900, 350),
    )

    with guard.task('browse'):
        guard.inspect(empty)
        guard.inspect(empty)
        guard.inspect(empty)


def test_a_status_bar_clock_does_not_disable_inside_task_detection() -> None:
    guard = _guard()
    frame = _snapshot(
        _box('12:30', 1000, 40, 1100, 80),
        *(
            _box(
                f'Mystery panel {index}',
                60 + (index % 3) * 380,
                300 + index * 90,
                400 + (index % 3) * 380,
                370 + index * 90,
            )
            for index in range(8)
        ),
    )

    def inspect_three() -> None:
        with guard.task('stuck executor'):
            guard.inspect(frame)
            guard.inspect(frame)
            guard.inspect(frame)

    with pytest.raises(RunAborted) as raised:
        inspect_three()

    assert raised.value.code is AbortCode.UNEXPECTED_SCREEN


def test_an_ns_product_label_outside_the_timer_band_does_not_mask_a_stuck_screen() -> None:
    guard = _guard()
    frame = _snapshot(
        _box('12s', 100, 300, 200, 340),
        *(
            _box(
                f'Mystery panel {index}',
                60 + (index % 3) * 380,
                400 + index * 90,
                400 + (index % 3) * 380,
                470 + index * 90,
            )
            for index in range(8)
        ),
    )

    def inspect_three() -> None:
        with guard.task('stuck executor'):
            guard.inspect(frame)
            guard.inspect(frame)
            guard.inspect(frame)

    with pytest.raises(RunAborted) as raised:
        inspect_three()

    assert raised.value.code is AbortCode.UNEXPECTED_SCREEN


def test_a_running_countdown_destination_does_not_count_as_a_stuck_task_screen() -> None:
    guard = _guard()
    destination = _snapshot(
        _box('Wireless Earbuds', 60, 300, 600, 350),
        TextBox(
            text='12s',
            box=((1080, 960), (1160, 960), (1160, 1000), (1080, 1000)),
            score=0.1,
        ),
        _box('12s', 1080, 900, 1160, 940),
    )

    with guard.task('browse'):
        guard.inspect(destination)
        guard.inspect(destination)
        guard.inspect(destination)


@pytest.mark.slow
def test_the_recorded_coin_store_is_not_an_unexpected_task_screen() -> None:
    with Image.open(ROOT / 'tests' / 'data' / 'states' / 'coin_store.png') as opened:
        image = opened.convert('RGB')

    def is_timer(box: TextBox) -> bool:
        text = box.text.strip().lower()
        return text.endswith('s') and text[:-1].isdigit()

    # Remove the chip so the countdown exemption cannot hide a missing marker:
    # the frame must classify as a known page on its own.
    boxes = tuple(box for box in RapidOcrEngine().read(image) if not is_timer(box))
    frame = Snapshot(
        image=image,
        boxes=boxes,
        captured_at=CAPTURED_AT,
        geometry=DeviceGeometry.from_frame(image.width, image.height, density=240, sdk=35),
    )
    guard = _guard()

    with guard.task('Explore sponsored items'):
        guard.inspect(frame)
        guard.inspect(frame)
        guard.inspect(frame)

    assert guard.streak == 0


def test_disarm_stops_all_inspection_after_an_abort() -> None:
    guard = _guard()
    guard.disarm()

    guard.inspect(_unknown())
    guard.inspect(_unknown())
    guard.inspect(_unknown())

    assert guard.streak == 0


def test_the_recovery_window_suspends_the_unexpected_streak() -> None:
    guard = _guard()
    unknown = _unknown()

    with guard.recovering():
        guard.inspect(unknown)
        guard.inspect(unknown)
        guard.inspect(unknown)

    assert guard.streak == 0

    def inspect_three() -> None:
        for _ in range(3):
            guard.inspect(unknown)

    with pytest.raises(RunAborted) as raised:
        inspect_three()

    assert raised.value.code is AbortCode.UNEXPECTED_SCREEN


def test_the_quiz_offer_copy_is_not_a_dangerous_control() -> None:
    guard = _guard()
    frame = _quiz_with_offer_copy()

    assert classify(frame).state is ScreenState.PAGE
    with guard.task('Take the coins quiz'):
        guard.inspect(frame)
        guard.inspect(frame)
        guard.inspect(frame)

    assert guard.streak == 0
    assert find_dangerous_controls(frame) == ()


@pytest.mark.parametrize(
    'copy',
    [
        'Can be applied directly at Checkout',
        'Coins credits can only be used on orders over C$10',
        'Redeemed coins credits have an expiration date',
        'Each order grants you rewards',
        'Checkout with no minimum spend',
    ],
)
def test_promotional_copy_mentioning_checkout_is_not_a_control(copy: str) -> None:
    frame = _snapshot(_box(copy, 100, 1000, 1100, 1060))

    assert find_dangerous_controls(frame) == ()


def test_a_dangerous_control_is_only_fatal_while_a_task_is_running() -> None:
    guard = _guard()
    frame = _danger()

    guard.inspect(frame)
    with pytest.raises(RunAborted) as raised, guard.task('coins quiz'):
        guard.inspect(frame)

    assert raised.value.code is AbortCode.DANGEROUS_CONTROL
    assert raised.value.failure.code is FailureCode.DANGEROUS_CONTROL
    assert 'Buy now' in raised.value.reason
    assert raised.value.screen.surface


@pytest.mark.parametrize('label', ['Add to cart', 'Place an order', 'Checkout', 'Purchase', 'Redeem'])
def test_each_spending_control_aborts_during_a_task(label: str) -> None:
    guard = _guard()

    with pytest.raises(RunAborted) as raised, guard.task('browse'):
        guard.inspect(_danger(label))

    assert raised.value.code is AbortCode.DANGEROUS_CONTROL
    assert label in raised.value.reason


@pytest.mark.parametrize(
    'label',
    ['Buy now C$12.99', 'Place order · C$12.99', 'Add to cart (2)', 'Checkout US $0.01'],
)
def test_a_control_with_a_price_or_count_suffix_still_aborts(label: str) -> None:
    guard = _guard()

    with pytest.raises(RunAborted) as raised, guard.task('browse'):
        guard.inspect(_danger(label))

    assert raised.value.code is AbortCode.DANGEROUS_CONTROL
    assert label in raised.value.reason


def test_a_two_line_spending_caption_still_aborts() -> None:
    guard = _guard()
    page = _snapshot(
        _box('Wireless Earbuds', 60, 300, 600, 350),
        _box('Place', 400, 1760, 700, 1810),
        _box('Order', 420, 1810, 680, 1860),
    )

    with pytest.raises(RunAborted) as raised, guard.task('browse'):
        guard.inspect(page)

    assert raised.value.code is AbortCode.DANGEROUS_CONTROL
    assert 'Place Order' in raised.value.reason


def test_the_coin_pages_own_redeem_entry_is_not_a_live_control_during_a_task() -> None:
    guard = _guard()
    page = _snapshot(
        _box('Coins', 100, 220, 300, 280),
        _box('52', 100, 400, 260, 460),
        _box('Coins credits to redeem >', 100, 330, 700, 380),
        _box('Redeem', 940, 340, 1100, 380),
        _box('Daily coins', 100, 560, 500, 610),
    )

    with guard.task('Daily coins'):
        guard.inspect(page)

    assert find_dangerous_controls(page) == ()
    assert [box.text for box in find_dangerous_controls(_snapshot(_box('Redeem', 940, 340, 1100, 380)))] == ['Redeem']


def test_a_lone_redeem_row_on_the_coin_page_is_still_exempt() -> None:
    guard = _guard()
    page = _snapshot(
        _box('Coins', 100, 220, 300, 280),
        _box('52', 100, 400, 260, 460),
        _box('Coins credits to redeem >', 100, 330, 700, 380),
        _box('Redeem', 940, 700, 1100, 760),
        _box('Daily coins', 100, 900, 500, 950),
    )

    with guard.task('Daily coins'):
        guard.inspect(page)

    assert find_dangerous_controls(page) == ()


def test_a_refused_task_row_on_the_list_is_not_a_live_purchase_control() -> None:
    guard = _guard()
    boost_list = _snapshot(
        _box('Coins boost', 100, 100, 500, 150),
        _box('Buy now', 100, 260, 900, 300),
        _box('GO', 980, 280, 1040, 320),
        _box('Place an order on this page', 100, 460, 900, 500),
        _box('GO', 980, 480, 1040, 520),
        _box('Add 5 items to your cart', 100, 660, 900, 700),
        _box('GO', 980, 680, 1040, 720),
    )

    # The short title would be live without the catalogue; the denied row is exempt.
    assert [box.text for box in find_dangerous_controls(boost_list)] == ['Buy now']
    with guard.task('Take the coins quiz'):
        guard.inspect(boost_list)


def test_a_row_without_a_textual_title_does_not_exempt_its_dangerous_neighbour() -> None:
    guard = _guard()
    page = _snapshot(
        _box('52', 100, 260, 200, 300),
        _box('GO', 980, 280, 1040, 320),
        _box('Buy now', 400, 1800, 700, 1860),
    )

    with pytest.raises(RunAborted) as raised, guard.task('Daily coins'):
        guard.inspect(page)

    assert raised.value.code is AbortCode.DANGEROUS_CONTROL


def test_a_dangerous_label_beside_an_allowed_rows_go_is_still_a_live_control() -> None:
    guard = _guard()
    page = _snapshot(
        _box('Coins boost', 100, 100, 500, 150),
        _box('Daily check-in', 100, 260, 700, 300),
        _box('Buy now', 720, 280, 900, 320),
        _box('GO', 980, 280, 1040, 320),
    )

    with pytest.raises(RunAborted) as raised, guard.task('Daily coins'):
        guard.inspect(page)

    assert raised.value.code is AbortCode.DANGEROUS_CONTROL
    assert 'Buy now' in raised.value.reason


def test_a_standalone_purchase_control_on_the_task_surface_still_aborts() -> None:
    guard = _guard()
    page = _snapshot(
        _box('Coins boost', 100, 100, 500, 150),
        _box('Daily check-in', 100, 260, 900, 300),
        _box('GO', 980, 280, 1040, 320),
        _box('Buy now', 400, 1800, 700, 1860),
    )

    with pytest.raises(RunAborted) as raised, guard.task('Daily coins'):
        guard.inspect(page)

    assert raised.value.code is AbortCode.DANGEROUS_CONTROL
    assert 'Buy now' in raised.value.reason


def test_the_known_surprise_product_detail_does_not_abort_for_its_two_buttons() -> None:
    guard = _guard()
    detail = _snapshot(
        _box('Item 1/3', 500, 120, 700, 170),
        _box('Wireless Earbuds', 60, 300, 600, 350),
        _box('Add to cart', 60, 1800, 300, 1860),
        _box('Buy now', 400, 1800, 700, 1860),
    )

    with guard.task('Browse surprise items'):
        guard.inspect(detail)

    assert guard.task_running is False


def test_the_product_detail_discount_copy_is_not_a_dangerous_control() -> None:
    detail = _snapshot(
        _box('Item 1/6', 40, 100, 300, 140),
        _box('Disc:C$31.27', 60, 300, 330, 340),
        _box('Applied', 350, 300, 520, 340),
        _box('C$30.00', 60, 350, 300, 390),
        _box('Add to cart', 393, 1860, 510, 1887),
        _box('Buy now', 895, 1859, 988, 1890),
    )
    guard = _guard()

    assert find_dangerous_controls(detail) == ()
    with guard.task('Browse surprise items'):
        guard.inspect(detail)
        guard.inspect(detail)
        guard.inspect(detail)

    assert guard.streak == 0


def test_a_generic_discount_feed_still_trips_the_guard_in_another_task() -> None:
    feed = _snapshot(
        _box('Disc:C$31.27', 60, 300, 330, 340),
        _box('Applied', 350, 300, 520, 340),
        _box('C$30.00', 60, 350, 300, 390),
        _box('Black Friday', 60, 420, 300, 460),
        _box('Free shipping', 60, 480, 300, 520),
        _box('7 sold', 60, 540, 240, 580),
        _box('Wireless CarPlay interface', 60, 600, 560, 640),
    )
    guard = _guard()

    def inspect_three() -> None:
        for _ in range(3):
            guard.inspect(feed)

    with pytest.raises(RunAborted) as raised, guard.task('Explore sponsored items'):
        inspect_three()

    assert raised.value.code is AbortCode.UNEXPECTED_SCREEN


def test_a_scrolled_surprise_grid_is_expected_only_for_the_surprise_task() -> None:
    grid = _snapshot(
        _box('Product A', 90, 300, 490, 355),
        _box('Product B', 690, 300, 1090, 355),
        _box('C$12.99', 90, 420, 300, 470),
        _box('C$13.99', 690, 420, 900, 470),
    )

    surprise = _guard()

    def inspect_surprise() -> None:
        for _ in range(3):
            surprise.inspect(grid)

    with surprise.task('Browse surprise item', key='surprise_items'):
        inspect_surprise()
    assert surprise.streak == 0

    one_card = _snapshot(_box('Product A', 90, 600, 490, 655), _box('C$12.99', 90, 700, 300, 750))
    bottom = _guard()

    def inspect_bottom() -> None:
        for _ in range(3):
            bottom.inspect(one_card)

    with bottom.task('Browse surprise items', key='surprise_items'):
        inspect_bottom()
    assert bottom.streak == 0

    other = _guard()

    def inspect_other() -> None:
        for _ in range(3):
            other.inspect(grid)

    with pytest.raises(RunAborted) as raised, other.task('Explore sponsored items', key='sponsored_items'):
        inspect_other()
    assert raised.value.code is AbortCode.UNEXPECTED_SCREEN


def test_the_search_landing_is_expected_only_for_the_search_task() -> None:
    landing = _snapshot(
        _box('Discover more', 60, 660, 400, 710),
        _box('Sneakers', 200, 800, 460, 850),
        _box('74k+ items', 200, 860, 380, 900),
    )
    unknown = Classification(state=ScreenState.UNKNOWN, score=0.0, evidence=())

    assert (
        safety._is_unexpected_inside_task(
            landing,
            unknown,
            Surface.SEARCH_LANDING,
            task_key='search_for_what_you_love',
        )
        is False
    )
    assert (
        safety._is_unexpected_inside_task(
            landing,
            unknown,
            Surface.SEARCH_LANDING,
            task_key='sponsored_items',
        )
        is True
    )

    results = _snapshot(
        _box('wireless phone', 235, 186, 413, 220),
        _box('200 sold', 47, 940, 301, 980),
        _box('C$32.99', 70, 1017, 257, 1076),
    )
    assert (
        safety._is_unexpected_inside_task(
            results,
            unknown,
            Surface.SEARCH_RESULTS,
            task_key='search_for_what_you_love',
        )
        is False
    )
    assert (
        safety._is_unexpected_inside_task(
            results,
            unknown,
            Surface.SEARCH_RESULTS,
            task_key='sponsored_items',
        )
        is True
    )


def test_the_product_detail_suffixed_purchase_captions_are_exempt() -> None:
    guard = _guard()
    detail = _snapshot(
        _box('Item 1/3', 500, 120, 700, 170),
        _box('Wireless Earbuds', 60, 300, 600, 350),
        _box('Add to cart C$12.99', 60, 1800, 400, 1860),
        _box('Buy now C$12.99', 500, 1800, 900, 1860),
    )

    with guard.task('Browse surprise items'):
        guard.inspect(detail)

    assert find_dangerous_controls(detail) == ()


def test_a_real_spending_control_on_a_product_detail_still_aborts() -> None:
    guard = _guard()
    detail = _snapshot(
        _box('Item 1/3', 500, 120, 700, 170),
        _box('Buy now', 400, 1800, 700, 1860),
        _box('Place order', 700, 1800, 1000, 1860),
    )

    with pytest.raises(RunAborted) as raised, guard.task('Browse surprise items'):
        guard.inspect(detail)

    assert raised.value.code is AbortCode.DANGEROUS_CONTROL
    assert 'Place order' in raised.value.reason


def test_a_product_photo_caption_is_exempt_only_on_the_surprise_grid() -> None:
    page = _snapshot(
        _box('Coins quiz', 55, 329, 433, 424),
        _box('Add to cart', 400, 1800, 700, 1860),
    )
    guard = _guard()

    with pytest.raises(RunAborted) as raised, guard.task('Browse surprise items', key='surprise_items'):
        guard.inspect(page)

    assert raised.value.code is AbortCode.DANGEROUS_CONTROL
    assert 'Add to cart' in raised.value.reason


def test_a_scrolled_surprise_grid_exempts_its_product_photo_caption() -> None:
    grid = _snapshot(
        _box('Product A', 90, 600, 490, 655),
        _box('Product B', 690, 600, 1090, 655),
        _box('C$12.99', 90, 700, 300, 750),
        _box('C$13.99', 690, 700, 900, 750),
        _box('Add to cart', 120, 520, 300, 545),
    )
    guard = _guard()

    assert [box.text for box in find_dangerous_controls(grid)] == ['Add to cart']
    assert find_dangerous_controls(grid, task_key='surprise_items') == ()
    with guard.task('Browse surprise items', key='surprise_items'):
        guard.inspect(grid)

    assert guard.streak == 0


def test_a_photo_caption_sidecar_price_does_not_become_the_control() -> None:
    frame = _snapshot(
        _box('Browse surprise items', 270, 200, 930, 270),
        _box('Tap 3 items on this page to earn coins', 253, 332, 946, 384),
        _box('Add To Cart', 100, 500, 240, 520),
        _box('C$12.99', 260, 500, 400, 520),
        _box('Product Alpha Long Name', 90, 600, 490, 655),
        _box('C$19.99', 90, 700, 300, 750),
    )

    assert [box.text for box in find_dangerous_controls(frame)] == ['Add To Cart']
    assert find_dangerous_controls(frame, task_key='surprise_items') == ()


def test_a_photo_caption_wrapped_over_two_boxes_does_not_become_the_control() -> None:
    frame = _snapshot(
        _box('Browse surprise items', 270, 200, 930, 270),
        _box('Tap 3 items on this page to earn coins', 253, 332, 946, 384),
        _box('Add to', 100, 500, 180, 520),
        _box('Cart', 190, 500, 250, 520),
        _box('Product Alpha Long Name', 90, 600, 490, 655),
        _box('C$19.99', 90, 700, 300, 750),
    )

    # The row fallback carries the wrapped caption while the task is not
    # surprise-scoped; the surprise exemption must remove the whole row.
    assert [box.text for box in find_dangerous_controls(frame)] == ['Add to']
    assert find_dangerous_controls(frame, task_key='surprise_items') == ()


def test_a_card_action_caption_without_a_previous_anchor_stays_dangerous() -> None:
    from aliexpress_coins.tasks.surprise import find_imagery_captions

    frame = _snapshot(
        _box('Browse surprise items', 270, 200, 930, 270),
        _box('Tap 3 items on this page to earn coins', 253, 332, 946, 384),
        _box('Product Alpha Long', 90, 600, 490, 655),
        _box('Product Beta Long', 690, 600, 1090, 655),
        _box('Add to cart', 100, 700, 300, 730),
        _box('Product Gamma Long', 90, 900, 490, 955),
        _box('Product Delta Long', 690, 900, 1090, 955),
    )
    guard = _guard()

    assert find_imagery_captions(frame) == ()
    assert [box.text for box in find_dangerous_controls(frame, task_key='surprise_items')] == ['Add to cart']
    with pytest.raises(RunAborted) as raised, guard.task('Browse surprise items', key='surprise_items'):
        guard.inspect(frame)

    assert raised.value.code is AbortCode.DANGEROUS_CONTROL
    assert 'Add to cart' in raised.value.reason


def test_imagery_caption_mapping_needs_a_product_tile() -> None:
    from aliexpress_coins.tasks.surprise import find_imagery_captions

    assert find_imagery_captions(_snapshot(_box('Add to cart', 400, 400, 700, 460))) == ()


def test_imagery_caption_mapping_ignores_anchors_outside_the_grid_band() -> None:
    from aliexpress_coins.tasks.surprise import find_imagery_captions

    frame = _snapshot(
        _box('C$99.99', 90, 100, 300, 150),
        _box('Product A', 90, 600, 490, 655),
        _box('Product B', 690, 600, 1090, 655),
        _box('C$12.99', 90, 700, 300, 750),
        _box('C$13.99', 690, 700, 900, 750),
        _box('C$1.99', 90, 1900, 300, 1950),
    )

    assert find_imagery_captions(frame) == ()


def test_a_lower_readable_balance_aborts_the_run() -> None:
    guard = _guard()
    guard.expect_balance(40.0)

    guard.inspect(_coins('42'))
    with pytest.raises(RunAborted) as raised:
        guard.inspect(_coins('39'))

    assert raised.value.code is AbortCode.BALANCE_DECREASED
    assert raised.value.failure.code is FailureCode.BALANCE_DECREASED
    assert '40' in raised.value.reason
    assert '39' in raised.value.reason
    assert 'Daily coins' in raised.value.screen.labels


def test_an_unreadable_or_rising_balance_is_safe() -> None:
    guard = _guard()
    guard.expect_balance(40.0)

    guard.inspect(_snapshot(_box('Coins credits to redeem', 100, 330, 700, 380)))
    guard.inspect(_coins('40'))
    guard.inspect(_coins('1,240'))

    assert guard.task_running is False


def test_a_balance_without_a_baseline_is_not_checked() -> None:
    guard = _guard()

    guard.inspect(_coins('1'))


def test_wrap_inspects_every_captured_frame() -> None:
    guard = _guard()
    frames = (_coins('40'), _coins('42'))
    indices = {'value': 0}

    def capture() -> Snapshot:
        frame = frames[min(indices['value'], len(frames) - 1)]
        indices['value'] += 1
        return frame

    wrapped = guard.wrap(capture)

    assert wrapped() is frames[0]
    assert wrapped() is frames[1]
    assert guard.frames == 2


def test_a_nested_task_context_keeps_the_outer_task_active() -> None:
    guard = _guard()

    with guard.task('outer'):
        with guard.task('inner'):
            assert guard.task_running is True
        assert guard.task_running is True

    assert guard.task_running is False


def test_low_confidence_ocr_is_not_a_dangerous_control() -> None:
    low = TextBox(
        text='Buy now',
        box=((400, 1800), (700, 1800), (700, 1860), (400, 1860)),
        score=0.1,
    )

    assert find_dangerous_controls(_snapshot(_box('Wireless Earbuds', 60, 300, 600, 350), low)) == ()


def test_empty_or_zero_height_text_is_not_a_control() -> None:
    zero_height = TextBox(
        text='Buy now',
        box=((400, 500), (700, 500), (700, 500), (400, 500)),
        score=0.99,
    )

    frame = _snapshot(_box('Wireless Earbuds', 60, 300, 600, 350), _box('', 60, 400, 600, 450), zero_height)

    assert find_dangerous_controls(frame) == ()


def test_a_display_headline_is_not_a_caption_sized_control() -> None:
    frame = _snapshot(
        _box('Item one', 60, 300, 600, 350),
        _box('Item two', 60, 360, 600, 410),
        _box('Item three', 60, 420, 600, 470),
        _box('Item four', 60, 480, 600, 530),
        _box('Buy now', 100, 900, 1100, 1400),
    )

    assert find_dangerous_controls(frame) == ()


def test_a_prominent_caption_on_small_body_text_is_still_a_control() -> None:
    frame = _snapshot(
        _box('Item one', 60, 300, 600, 320),
        _box('Item two', 60, 360, 600, 380),
        _box('Item three', 60, 420, 600, 440),
        _box('Item four', 60, 480, 600, 500),
        _box('Buy now', 100, 1000, 1100, 1100),
    )

    assert [box.text for box in find_dangerous_controls(frame)] == ['Buy now']


def test_the_product_detail_split_add_to_cart_caption_is_exempt() -> None:
    detail = _snapshot(
        _box('Item 1/3', 500, 120, 700, 170),
        _box('Add to', 60, 1800, 300, 1850),
        _box('Cart', 60, 1850, 300, 1900),
    )

    assert find_dangerous_controls(detail) == ()


def test_the_guard_rejects_a_non_positive_limit() -> None:
    with pytest.raises(ValueError, match='limit must be positive'):
        SafetyGuard(limit=0)


def test_the_abort_record_is_report_safe() -> None:
    guard = _guard()

    def inspect_three() -> None:
        for _ in range(3):
            guard.inspect(_unknown())

    with pytest.raises(RunAborted) as raised:
        inspect_three()

    record = raised.value.as_dict()
    screen = cast(dict[str, Any], record['screen'])
    failure = cast(dict[str, Any], record['failure'])
    assert record['code'] == 'unexpected_screen'
    assert screen['labels']
    assert failure['code'] == 'unexpected_screen'


def test_redeem_destination_copy_is_not_a_control_but_a_bare_redeem_is() -> None:
    frame = _snapshot(
        _box('Coins credits to redeem', 100, 330, 700, 380),
        _box('YOU CAN NOW REDEEM!', 100, 700, 1100, 780),
    )

    assert find_dangerous_controls(frame) == ()
    assert [box.text for box in find_dangerous_controls(_snapshot(_box('Redeem', 940, 340, 1100, 380)))] == ['Redeem']
