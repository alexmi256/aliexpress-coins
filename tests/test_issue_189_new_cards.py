"""The 2026-11-30 card layout: title, optional badge, ``+1``, subtitle, ``GO`` (#189).

The measured failure was the card reader, not reconciliation. On the sheet the
title-to-``GO`` centre gap is about 116 px while the frame-derived action band is
113.6 px, so the splitter left the title in its own action-less row. ``Search
for what you love`` therefore became a card-structure failure and ``Browse
recently viewed items`` was read from its subtitle, while the run had nothing to
dispatch.

These tests replay the two live 2026-11-30 frames through the real roster
reader and the browse executor's row lookup. They never reach a device. The
frames are full 1200x2000 captures; the balance pill is masked and their
provenance is recorded in ``tests/data/flows/README.md``.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from PIL import Image

from aliexpress_coins.perception.geometry import DeviceGeometry
from aliexpress_coins.perception.layout import parse_progress_badge
from aliexpress_coins.perception.ocr import RapidOcrEngine
from aliexpress_coins.perception.snapshot import Snapshot, TextBox
from aliexpress_coins.tasks.browse import find_task_row
from aliexpress_coins.tasks.catalogue import TaskCatalogue, load_task_catalogue
from aliexpress_coins.tasks.discovery import (
    DiscoveryRoute,
    Roster,
    enumerate_roster,
    merge_rosters,
)

ROOT = Path(__file__).resolve().parents[1]
FLOWS = ROOT / 'tests' / 'data' / 'flows'
CATALOGUE_PATH = ROOT / 'specs' / 'tasks.yaml'
CAPTURED_AT = datetime(2026, 11, 30, 19, 36, tzinfo=UTC)
SHEET_TOP = FLOWS / 'earn_more_coins_issue_189_sheet_top.png'
SHEET_BOTTOM = FLOWS / 'earn_more_coins_issue_189_sheet_bottom.png'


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


@pytest.fixture(scope='module')
def engine() -> RapidOcrEngine:
    return RapidOcrEngine()


@pytest.fixture(scope='module')
def catalogue() -> TaskCatalogue:
    return load_task_catalogue(CATALOGUE_PATH)


@pytest.fixture(scope='module')
def frames(engine: RapidOcrEngine) -> dict[str, Snapshot]:
    return {
        'top': _load(SHEET_TOP, engine),
        'bottom': _load(SHEET_BOTTOM, engine),
    }


def _union(frames: dict[str, Snapshot], catalogue: TaskCatalogue) -> Roster:
    rosters = [enumerate_roster(frame, catalogue, route=DiscoveryRoute.BOOST) for frame in frames.values()]
    merged = rosters[0]
    for roster in rosters[1:]:
        merged = merge_rosters(merged, roster)
    return merged


def test_all_six_rows_parse_from_the_recorded_frames(
    frames: dict[str, Snapshot],
    catalogue: TaskCatalogue,
) -> None:
    roster = _union(frames, catalogue)
    entries = {entry.title: entry for entry in roster.entries}

    search = entries['Search for what you love']
    assert search.key == 'search_for_what_you_love'
    assert search.action is not None
    assert search.progress_text == '0/2'
    assert search.subtitle == 'Earn by using keywords to explore items'

    order = entries['Place an order on this page']
    assert order.denied
    assert order.rule == 'spending_order'
    assert order.progress_text == '0/3'
    assert order.card_patterns == ()

    recently = entries['Browse recently viewed items']
    assert recently.key == 'recently_viewed'
    assert recently.action is not None
    assert recently.subtitle == 'Coins deal on viewed, in-cart items'

    checkin = entries['Check in to win Shopping credits']
    assert checkin.key == 'shopping_credits_checkin'
    assert checkin.action is not None
    assert checkin.subtitle == "Don't forget to check in today!"

    water = entries['Water to win a US $0.10 prize']
    assert water.denied
    assert water.rule == 'currency_water'

    share = entries['Share coins with friends']
    assert share.denied
    assert share.rule == 'social'
    assert share.progress_text == '0/3'

    assert roster.card_structure_failures == 0
    assert roster.unreadable_count == 0
    assert roster.warning is None
    assert {entry.title for entry in roster.dispatchable_entries} == {
        'Search for what you love',
        'Browse recently viewed items',
        'Check in to win Shopping credits',
    }


def test_a_card_without_a_progress_badge_still_parses(
    frames: dict[str, Snapshot],
    catalogue: TaskCatalogue,
) -> None:
    roster = enumerate_roster(frames['top'], catalogue, route=DiscoveryRoute.BOOST)
    entry = next(entry for entry in roster.entries if entry.title == 'Browse recently viewed items')

    assert entry.progress is None
    assert entry.progress_text is None
    assert entry.action is not None
    assert entry.dispatchable


def test_the_reward_marker_is_not_read_as_the_progress_badge(
    frames: dict[str, Snapshot],
    catalogue: TaskCatalogue,
) -> None:
    roster = enumerate_roster(frames['top'], catalogue, route=DiscoveryRoute.BOOST)
    search = next(entry for entry in roster.entries if entry.title == 'Search for what you love')

    assert parse_progress_badge('+1') is None
    assert search.progress_text == '0/2'
    assert any(box.text == '+1' for box in search.row.boxes)


def test_the_executor_finds_the_action_on_the_new_card(
    frames: dict[str, Snapshot],
    catalogue: TaskCatalogue,
) -> None:
    roster = enumerate_roster(frames['top'], catalogue, route=DiscoveryRoute.BOOST)
    for title in ('Search for what you love', 'Browse recently viewed items'):
        entry = next(entry for entry in roster.entries if entry.title == title)
        assert entry.spec is not None
        row, action, badge = find_task_row(
            frames['top'],
            title,
            subtitle_patterns=entry.card_patterns,
        )
        assert row is not None, title
        assert action is not None, title
        assert action.text.strip().casefold() in {'go', 'g0', 'gd', 'od'}

    recently = next(entry for entry in roster.entries if entry.title == 'Browse recently viewed items')
    assert recently.spec is not None
    _, _, badge = find_task_row(
        frames['top'],
        'Browse recently viewed items',
        subtitle_patterns=recently.card_patterns,
    )
    assert badge is None


def test_a_split_recently_viewed_card_rejoins_from_its_card_subtitle(
    catalogue: TaskCatalogue,
) -> None:
    """The measured subtitle proves ownership; arbitrary copy would not."""
    frame = _snapshot(
        _box('Browse recently viewed items', 100, 400, 900, 450),
        _box('Coins deal on viewed, in-cart', 100, 510, 800, 560),
        _box('GO', 980, 530, 1040, 580),
        _box('items', 100, 590, 300, 640),
        _box('+1', 100, 670, 160, 720),
    )

    roster = enumerate_roster(frame, catalogue, route=DiscoveryRoute.BOOST)
    entry = next(entry for entry in roster.entries if entry.key == 'recently_viewed')

    assert entry.title == 'Browse recently viewed items'
    assert entry.subtitle == 'Coins deal on viewed, in-cart items'
    assert entry.action is not None
    row, action, badge = find_task_row(frame, entry.title, subtitle_patterns=entry.card_patterns)
    assert row is not None
    assert action is not None
    assert badge is None


def test_a_split_super_discounts_card_rejoins_from_its_card_subtitle(
    catalogue: TaskCatalogue,
) -> None:
    """The live 2026-11-30 card wrapped 'Check out this page for 15' / 'seconds'."""
    frame = _snapshot(
        _box('View Super discounts', 100, 400, 800, 450),
        _box('Check out this page for 15', 100, 510, 800, 560),
        _box('GO', 980, 530, 1040, 580),
        _box('seconds', 100, 590, 300, 640),
        _box('+1', 100, 670, 160, 720),
    )

    roster = enumerate_roster(frame, catalogue, route=DiscoveryRoute.BOOST)
    entry = next(entry for entry in roster.entries if entry.key == 'super_discounts')

    assert entry.title == 'View Super discounts'
    assert entry.subtitle == 'Check out this page for 15 seconds'
    assert entry.action is not None
    assert roster.card_structure_failures == 0
    row, action, _badge = find_task_row(frame, entry.title, subtitle_patterns=entry.card_patterns)
    assert row is not None
    assert action is not None


def test_a_titled_card_with_broken_structure_is_named_not_dropped(
    catalogue: TaskCatalogue,
) -> None:
    frame = _snapshot(_box('Search for what you love', 247, 655, 727, 706))

    roster = enumerate_roster(frame, catalogue, route=DiscoveryRoute.BOOST)

    assert roster.card_structure_failures == 1
    assert roster.card_structure_titles == ('Search for what you love',)
    assert roster.warning == ("'Search for what you love' had no readable card structure and were not counted")
    assert roster.incomplete is True


def test_a_badge_and_reward_do_not_lend_the_next_rows_action(
    catalogue: TaskCatalogue,
) -> None:
    """A marker or arbitrary wrapped text is not ownership (#183/#189)."""
    frame = _snapshot(
        _box('Daily check-in', 100, 400, 700, 450),
        _box('Mystery task', 100, 510, 700, 560),
        _box('0/3', 900, 520, 1000, 550),
        _box('GO', 980, 540, 1040, 580),
        _box('A mystery subtitle line', 100, 590, 700, 640),
        _box('+1', 100, 670, 160, 720),
    )

    roster = enumerate_roster(frame, catalogue, route=DiscoveryRoute.BOOST)

    assert not any(entry.title == 'Daily check-in' and entry.action is not None for entry in roster.entries)
    assert not any(entry.title == 'Daily check-in' and entry.dispatchable for entry in roster.entries)
    spec = catalogue.allowed_by_key('boost_checkin')
    row, action, _badge = find_task_row(frame, 'Daily check-in', subtitle_patterns=spec.label_patterns)
    assert row is not None
    assert action is None


def test_a_partial_wrapped_title_is_reported_not_dropped(
    frames: dict[str, Snapshot],
    catalogue: TaskCatalogue,
) -> None:
    """The top frame cuts ``credits`` from its card; the family must not vanish."""
    roster = enumerate_roster(frames['top'], catalogue, route=DiscoveryRoute.BOOST)

    assert roster.card_structure_titles == ('Check in to win Shopping credits',)
    assert roster.card_structure_keys == ('shopping_credits_checkin',)
    assert roster.incomplete is True
    assert "'Check in to win Shopping credits' had no readable card structure" in (roster.warning or '')


def test_a_wrapped_title_rejoins_before_the_catalogue_lookup(
    catalogue: TaskCatalogue,
) -> None:
    """The live card can split ``Check in to win Shopping`` / ``credits``."""
    frame = _snapshot(
        _box('Check in to win Shopping', 100, 400, 700, 450),
        _box('credits', 100, 510, 300, 560),
        _box('GO', 980, 530, 1040, 580),
        _box("Don't forget to check in today!", 100, 590, 700, 640),
        _box('+1', 100, 670, 160, 720),
    )

    roster = enumerate_roster(frame, catalogue, route=DiscoveryRoute.BOOST)

    entry = next(entry for entry in roster.entries if entry.key == 'shopping_credits_checkin')
    assert entry.title == 'Check in to win Shopping credits'
    assert entry.subtitle == "Don't forget to check in today!"
    assert entry.dispatchable
    _row, action, _badge = find_task_row(
        frame,
        'Check in to win Shopping credits',
        subtitle_patterns=entry.card_patterns,
    )
    assert action is not None


def test_a_fuzzy_partial_title_is_reported_not_dropped(
    catalogue: TaskCatalogue,
) -> None:
    """One OCR box with ``credite`` still names the family (#189)."""
    frame = _snapshot(_box('Check in to win Shopping credite', 100, 400, 800, 450))

    roster = enumerate_roster(frame, catalogue, route=DiscoveryRoute.BOOST)

    assert roster.card_structure_titles == ('Check in to win Shopping credits',)
    assert roster.card_structure_keys == ('shopping_credits_checkin',)
    assert roster.incomplete is True


def test_an_unreadable_card_survives_a_later_read(
    frames: dict[str, Snapshot],
    catalogue: TaskCatalogue,
) -> None:
    broken = enumerate_roster(
        _snapshot(_box('Search for what you love', 247, 655, 727, 706)),
        catalogue,
        route=DiscoveryRoute.BOOST,
    )
    later = enumerate_roster(frames['bottom'], catalogue, route=DiscoveryRoute.BOOST)

    merged = merge_rosters(broken, later)

    assert 'Search for what you love' in merged.card_structure_titles
    assert merged.card_structure_failures == 1
    assert merged.incomplete is True
