"""Issue #217: the app's bottom-navigation ``BUY`` tab is chrome, not a control.

The committed PNG is the abort frame from run ``20261204T132528Z`` with the
operator search text and notification badge masked, never cropped. Its JSON
sidecar carries the measured OCR polygons from that masked frame, so the tests
replay the real home feed without going near the device.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from PIL import Image

from aliexpress_coins.perception.geometry import DeviceGeometry
from aliexpress_coins.perception.snapshot import Snapshot, TextBox
from aliexpress_coins.runner import safety
from aliexpress_coins.runner.safety import (
    AbortCode,
    RunAborted,
    SafetyGuard,
    find_control_captions,
    find_dangerous_controls,
)
from aliexpress_coins.tasks.catalogue import TaskCatalogue, load_task_catalogue

ROOT = Path(__file__).resolve().parents[1]
STATES = ROOT / 'tests' / 'data' / 'states'
HOME_FRAME = STATES / 'home_feed_nav_buy_20261204.png'
HOME_BOXES = STATES / 'home_feed_nav_buy_20261204.json'
CATALOGUE: TaskCatalogue = load_task_catalogue(ROOT / 'specs' / 'tasks.yaml')
CAPTURED_AT = datetime(2026, 12, 4, 13, 36, 5, 995041, tzinfo=UTC)
NAV_TABS = {'Home', 'Shop', 'BUY', 'Cart', 'Account'}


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


def _quad(raw: list[Any]) -> tuple[tuple[float, float], tuple[float, float], tuple[float, float], tuple[float, float]]:
    points = [(float(point[0]), float(point[1])) for point in raw]
    if len(points) != 4:
        raise ValueError(f'an OCR quad needs four points, got {len(points)}')
    return points[0], points[1], points[2], points[3]


@pytest.fixture(scope='module')
def home_frame() -> Snapshot:
    payload = cast(dict[str, Any], json.loads(HOME_BOXES.read_text(encoding='utf-8')))
    with Image.open(HOME_FRAME) as opened:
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


def _scaled(frame: Snapshot, size: tuple[int, int]) -> Snapshot:
    width, height = size
    scale_x, scale_y = width / frame.width, height / frame.height

    def scale(point: tuple[float, float]) -> tuple[float, float]:
        return point[0] * scale_x, point[1] * scale_y

    boxes = tuple(
        TextBox(
            text=box.text,
            box=(scale(box.box[0]), scale(box.box[1]), scale(box.box[2]), scale(box.box[3])),
            score=box.score,
        )
        for box in frame.boxes
    )
    image = frame.image.resize(size, Image.Resampling.LANCZOS)
    return Snapshot(
        image=image,
        boxes=boxes,
        captured_at=frame.captured_at,
        geometry=DeviceGeometry.from_frame(width, height, density=320, sdk=35),
    )


def test_the_fixture_is_the_captured_home_feed_with_its_bottom_navigation(home_frame: Snapshot) -> None:
    assert (home_frame.width, home_frame.height) == (1200, 2000)
    labels = {box.text.strip() for box in home_frame.boxes}
    assert labels >= NAV_TABS
    # The operator's search text and notification badge were masked before commit.
    assert not any('Cordless' in box.text or 'Home & Office' in box.text for box in home_frame.boxes)


def test_the_navigation_band_is_derived_from_the_visible_tabs(home_frame: Snapshot) -> None:
    band = safety._navigation_band(home_frame)

    assert band is not None
    top, bottom = band
    buy = next(box for box in home_frame.boxes if box.text == 'BUY')
    assert top < buy.center[1] < bottom
    assert bottom <= home_frame.height


def test_a_stray_nav_label_above_the_bottom_row_does_not_disable_the_band(home_frame: Snapshot) -> None:
    stray = _box('Home', 100, 1680, 200, 1710)
    frame = replace(home_frame, boxes=(*home_frame.boxes, stray))

    band = safety._navigation_band(frame)

    assert band == safety._navigation_band(home_frame)
    assert find_dangerous_controls(frame) == ()


@pytest.mark.parametrize('stray_top', [1810, 1830])
def test_a_nearby_taller_nav_label_does_not_widen_the_band(
    home_frame: Snapshot,
    stray_top: int,
) -> None:
    stray = _box('Home', 100, stray_top, 200, stray_top + 40)
    frame = replace(home_frame, boxes=(*home_frame.boxes, stray, _box('Buy now', 400, 1770, 700, 1830)))

    assert safety._navigation_band(frame) == safety._navigation_band(home_frame)
    assert [box.text for box in find_dangerous_controls(frame)] == ['Buy now']
    guard = SafetyGuard(catalogue=CATALOGUE)
    with pytest.raises(RunAborted) as raised, guard.task('Browse recently viewed items'):
        guard.inspect(frame)

    assert raised.value.code is AbortCode.DANGEROUS_CONTROL
    assert 'outside the navigation band' in raised.value.reason


def test_a_zero_height_frame_has_no_navigation_band() -> None:
    zero = cast(Snapshot, SimpleNamespace(height=0, width=0, boxes=()))

    assert safety._navigation_band(zero) is None


def test_scattered_tab_labels_are_not_one_navigation_row() -> None:
    frame = _snapshot(
        _box('Home', 94, 1700, 143, 1730),
        _box('Shop', 316, 1800, 362, 1830),
        _box('Cart', 841, 1850, 878, 1880),
    )

    assert safety._navigation_band(frame) is None


def test_tab_labels_clustered_in_one_corner_are_not_a_navigation_bar() -> None:
    frame = _snapshot(
        _box('Home', 300, 1800, 349, 1830),
        _box('Shop', 400, 1800, 446, 1830),
        _box('Cart', 500, 1800, 537, 1830),
    )

    assert safety._navigation_band(frame) is None


def test_a_cluster_taller_than_a_navigation_row_is_not_a_band() -> None:
    frame = _snapshot(
        _box('Home', 100, 1600, 300, 1700),
        _box('Shop', 300, 1700, 500, 1800),
        _box('Cart', 500, 1800, 700, 1900),
    )

    assert safety._navigation_band(frame) is None


def test_the_nav_buy_tab_is_not_a_dangerous_control(home_frame: Snapshot) -> None:
    assert find_dangerous_controls(home_frame) == ()
    assert find_control_captions(home_frame) == ()

    guard = SafetyGuard(catalogue=CATALOGUE)
    with guard.task('Browse recently viewed items'):
        guard.inspect(home_frame)

    assert guard.failure is None


def test_the_position_namer_places_the_nav_tab_inside_the_band(home_frame: Snapshot) -> None:
    buy = next(box for box in home_frame.boxes if box.text == 'BUY')
    position = safety._control_position(home_frame, buy)

    assert f'at y={buy.center[1]:.0f}' in position
    assert 'inside the navigation band' in position


def test_a_content_area_buy_now_on_the_home_feed_still_aborts(home_frame: Snapshot) -> None:
    frame = replace(home_frame, boxes=(*home_frame.boxes, _box('Buy now', 400, 1500, 700, 1560)))

    assert [box.text for box in find_dangerous_controls(frame)] == ['Buy now']
    guard = SafetyGuard(catalogue=CATALOGUE)
    with pytest.raises(RunAborted) as raised, guard.task('Browse recently viewed items'):
        guard.inspect(frame)

    assert raised.value.code is AbortCode.DANGEROUS_CONTROL
    assert raised.value.failure.code.value == 'dangerous_control'
    reason = raised.value.reason
    band = safety._navigation_band(frame)
    assert band is not None
    assert "'Buy now'" in reason
    assert 'at y=1530' in reason
    assert f'outside the navigation band (y {band[0]:.0f}-{band[1]:.0f})' in reason
    assert reason in raised.value.failure.detail


def test_a_bottom_buy_without_the_navigation_tabs_is_still_live() -> None:
    frame = _snapshot(
        _box('Wireless Earbuds', 60, 300, 600, 350),
        _box('BUY', 571, 1861, 624, 1887),
    )

    assert [box.text for box in find_dangerous_controls(frame)] == ['BUY']
    guard = SafetyGuard(catalogue=CATALOGUE)
    with pytest.raises(RunAborted) as raised, guard.task('Browse recently viewed items'):
        guard.inspect(frame)

    assert raised.value.code is AbortCode.DANGEROUS_CONTROL
    assert 'with no navigation band detected' in raised.value.reason


def test_the_band_is_a_frame_fraction_not_a_stored_pixel_row(home_frame: Snapshot) -> None:
    phone = _scaled(home_frame, (1080, 1920))
    band = safety._navigation_band(phone)
    home_band = safety._navigation_band(home_frame)

    assert band is not None
    assert home_band is not None
    assert find_dangerous_controls(phone) == ()
    buy = next(box for box in phone.boxes if box.text == 'BUY')
    assert band[0] < buy.center[1] < band[1]
    assert abs(band[0] / phone.height - home_band[0] / home_frame.height) < 0.01
