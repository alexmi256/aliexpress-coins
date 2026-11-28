"""Issue #181: a complete sheet outranks the catalogue's static round limit.

Today's shape is a repeatable family that completed one round and then vanished
while ``max_per_run`` still had room. The three recorded viewports are replayed
as one bottomed-out sheet, not as a sample count: a complete enumeration that
does not offer the family any more means the day's rounds are over. A partial
read proves nothing and keeps the night open, and a live ``GO`` left unclaimed
is still a real failure, reported as its own state.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest

from aliexpress_coins.control.controller import Controller
from aliexpress_coins.control.popups import PopupCorpus, load_popup_corpus
from aliexpress_coins.runner import engine
from aliexpress_coins.runner.engine import EngineResult, RunContext
from aliexpress_coins.runner.report import RunStatus
from aliexpress_coins.runner.state import DailyStateStore
from aliexpress_coins.tasks.catalogue import TaskCatalogue, load_task_catalogue
from aliexpress_coins.tasks.discovery import (
    DiscoveryRoute,
    Roster,
    enumerate_roster,
    merge_rosters,
)
from aliexpress_coins.tasks.surface import Surface, SurfaceRoute
from tests.test_issue_149_rotation import _observation, _ScriptedObserver
from tests.test_runner_engine import (
    CAPTURED_AT,
    _box,
    _Capture,
    _coin_frame,
    _context,
    _seed_other_families,
    _snapshot,
    _surface,
)

ROOT = Path(__file__).resolve().parents[1]
CATALOGUE: TaskCatalogue = load_task_catalogue(ROOT / 'specs' / 'tasks.yaml')
CORPUS: PopupCorpus = load_popup_corpus(ROOT / 'specs' / 'popups.yaml')

# The three viewports recorded on 2026-11-28, top to bottom. ``GO`` is a live
# action; ``✓`` is the drawn claim already on the card.
_VIEWPORTS: tuple[tuple[tuple[str, str, str], ...], ...] = (
    (
        ('Place an order on this page', 'Place an order', 'GO'),
        ('Add 5 items to your cart', 'Add 5 items', 'GO'),
        ('Water to win a US $0.10 prize', 'Water to win', 'GO'),
        ('Share coins with friends', 'Share coins', 'GO'),
    ),
    (
        ('Browse recently viewed items', 'Coins deal on viewed, in-cart items', '✓'),
        ('Check in to win Shopping credits', "Don't forget to check in today", '✓'),
        ('Add a coins shortcut', 'One tap away from your daily rewards', '✓'),
        ('Add & start using our widget', 'Add our widget to your homescreen', '✓'),
    ),
    (
        ('Add a coins shortcut', 'One tap away from your daily rewards', '✓'),
        ('Add & start using our widget', 'Add our widget to your homescreen', '✓'),
        ('Turn on notifications', 'Stay informed when rewards drop', '✓'),
    ),
)


def _viewport_frame(index: int) -> Any:
    boxes = [_box('Coins boost', 100, 100, 500, 150)]
    for row_index, (title, subtitle, action) in enumerate(_VIEWPORTS[index]):
        top = 260 + row_index * 170
        boxes.append(_box(title, 100, top, 800, top + 40))
        boxes.append(_box(subtitle, 100, top + 45, 900, top + 75))
        left = 900 if action == '✓' else 980
        boxes.append(_box(action, left, top + 20, left + 60, top + 60))
    return _snapshot(*boxes)


def _viewport_roster(index: int) -> Roster:
    return replace(
        enumerate_roster(_viewport_frame(index), CATALOGUE, route=DiscoveryRoute.BOOST),
        surface_variant=Surface.BOOST_PAGE,
        routes_taken=(SurfaceRoute.SHORTCUT,),
    )


def _recorded_sheet() -> Roster:
    """The union of the three viewports, read to the bottom of the list."""
    sheet = _viewport_roster(0)
    for index in (1, 2):
        sheet = merge_rosters(sheet, _viewport_roster(index))
    return replace(sheet, scroll_count=2, scroll_attempts=2)


def _surprise_roster() -> Roster:
    frame = _snapshot(
        _box('Coins boost', 100, 100, 500, 150),
        _box('Browse surprise items', 100, 260, 800, 300),
        _box('Tap 3 items on this page', 100, 305, 900, 335),
        _box('GO', 980, 280, 1040, 320),
    )
    return replace(
        enumerate_roster(frame, CATALOGUE, route=DiscoveryRoute.BOOST),
        surface_variant=Surface.BOOST_PAGE,
        routes_taken=(SurfaceRoute.SHORTCUT,),
        scroll_count=2,
        scroll_attempts=2,
    )


def _rotation(report: Any) -> dict[str, Any]:
    return cast(dict[str, Any], cast(dict[str, Any], report.roster)['rotation'])


def _context_for(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    roster: Roster,
    *,
    max_tasks: int = 12,
) -> RunContext:
    _surface(monkeypatch, roster, _viewport_frame(2))
    context = _context(
        tmp_path,
        capture=_Capture(_viewport_frame(2), _coin_frame()),
        catalogue=CATALOGUE,
        corpus=CORPUS,
        max_tasks=max_tasks,
    )
    scripted = _ScriptedObserver(roster, [_observation(index, roster) for index in range(1, 8)])
    monkeypatch.setattr(engine, '_observe', lambda *args, **kwargs: scripted.observe())
    context.observer = cast(Any, scripted)
    return context


def _late_run(context: RunContext, roster: Roster, *, keep: set[str] | None = None) -> None:
    """Seed an afternoon run: everything else was claimed, surprise once."""
    _seed_other_families(context, CATALOGUE, roster, keep=keep or {'surprise_items'})
    context.state.record('surprise_items')


def test_the_three_recorded_viewports_are_one_complete_sheet_without_surprise() -> None:
    sheet = _recorded_sheet()

    assert sheet.enumeration_complete is True
    assert sheet.incomplete is False
    keys = {entry.key for entry in sheet.allowed_entries if entry.key is not None}
    assert {'recently_viewed', 'shopping_credits_checkin', 'notifications'} <= keys
    assert 'surprise_items' not in keys
    # A top-screen-only frame is not evidence about the rows below the fold.
    assert _viewport_roster(0).enumeration_complete is False


@pytest.mark.parametrize(
    'kind',
    ['scroll_limit', 'scroll_lost', 'unreadable', 'card', 'unassigned'],
)
def test_a_partial_sheet_is_not_a_complete_enumeration(kind: str) -> None:
    sheet = _recorded_sheet()
    if kind == 'scroll_limit':
        sheet = replace(sheet, scroll_limit_reached=True)
    elif kind == 'scroll_lost':
        sheet = replace(sheet, scroll_surface_lost=True)
    elif kind == 'unreadable':
        sheet = replace(sheet, unreadable_count=1)
    elif kind == 'card':
        sheet = replace(sheet, card_structure_failures=1)
    else:
        sheet = replace(sheet, unassigned_action_count=1)

    assert sheet.enumeration_complete is False


def test_the_family_state_helpers_handle_a_missing_roster(tmp_path: Path) -> None:
    state = DailyStateStore(tmp_path / 'state', clock=lambda: CAPTURED_AT)

    assert engine._offered_unclaimed_keys(None, CATALOGUE, state, {}) == ()
    assert (
        engine._no_more_rounds_keys(
            _recorded_sheet(),
            CATALOGUE,
            state,
            {},
            complete_enumeration=False,
        )
        == ()
    )


@pytest.mark.slow
def test_a_completed_family_absent_from_a_complete_sheet_is_no_more_rounds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sheet = _recorded_sheet()
    context = _context_for(tmp_path, monkeypatch, sheet)
    _late_run(context, sheet)

    report = engine.run_once(context)

    rotation = _rotation(report)
    assert rotation['no_more_rounds_families'] == ['surprise_items']
    assert rotation['unread_families'] == []
    assert rotation['offered_unclaimed_families'] == []
    assert report.night is not None
    assert report.night['outcome'] == 'exhausted'
    assert context.state.snapshot().completed_night is True
    line = next(
        line
        for line in report.summary_path.read_text(encoding='utf-8').splitlines()
        if line.startswith('- **Rotation:**')
    )
    assert 'no more rounds offered today' in line
    assert 'surprise_items' in line
    assert 'claimable but unseen' not in line


@pytest.mark.slow
def test_a_single_top_viewport_cannot_withdraw_a_family(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sheet = _viewport_roster(0)
    assert sheet.enumeration_complete is False
    context = _context_for(tmp_path, monkeypatch, sheet)
    _late_run(context, sheet)

    report = engine.run_once(context)

    rotation = _rotation(report)
    assert rotation['no_more_rounds_families'] == []
    assert 'surprise_items' in cast(list[str], rotation['unread_families'])
    assert context.state.snapshot().completed_night is False


@pytest.mark.slow
def test_a_family_completed_during_the_run_then_withdrawn_is_no_more_rounds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    initial = _surprise_roster()
    withdrawn = replace(_viewport_roster(0), scroll_count=2, scroll_attempts=2)
    assert initial.enumeration_complete is True
    assert withdrawn.enumeration_complete is True
    _surface(monkeypatch, initial, _viewport_frame(2))
    context = _context(
        tmp_path,
        capture=_Capture(_viewport_frame(2), _coin_frame()),
        catalogue=CATALOGUE,
        corpus=CORPUS,
        max_tasks=1,
    )
    scripted = _ScriptedObserver(
        initial,
        [_observation(1, initial), *(_observation(index, withdrawn) for index in range(2, 8))],
    )
    monkeypatch.setattr(engine, '_observe', lambda *args, **kwargs: scripted.observe())
    context.observer = cast(Any, scripted)
    _seed_other_families(context, CATALOGUE, initial, keep={'surprise_items'})

    def dispatch(_context: RunContext, _controller: Controller, entry: Any) -> EngineResult:
        _context.state.record(entry.key or '')
        return EngineResult('completed', 'progress_badge', 'the row moved', True, {'key': entry.key})

    monkeypatch.setattr(engine, '_dispatch_entry', dispatch)

    report = engine.run_once(context)

    rotation = _rotation(report)
    assert rotation['no_more_rounds_families'] == ['surprise_items']
    assert rotation['offered_unclaimed_families'] == []


@pytest.mark.slow
def test_a_partially_read_sheet_keeps_the_completed_family_unread_and_the_night_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sheet = replace(_recorded_sheet(), scroll_limit_reached=True)
    context = _context_for(tmp_path, monkeypatch, sheet)
    _late_run(context, sheet)

    report = engine.run_once(context)

    rotation = _rotation(report)
    assert rotation['no_more_rounds_families'] == []
    assert 'surprise_items' in cast(list[str], rotation['unread_families'])
    assert context.state.snapshot().completed_night is False
    assert report.night is not None
    assert report.night['outcome'] == 'incomplete_roster'


@pytest.mark.slow
def test_an_offered_but_undispatched_row_is_reported_as_its_own_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    frame = _snapshot(
        _box('Coins boost', 100, 100, 500, 150),
        _box('Take the coins quiz', 100, 260, 800, 300),
        _box('Answer one question', 100, 305, 900, 335),
        _box('GO', 980, 280, 1040, 320),
        _box('Browse surprise items', 100, 430, 800, 470),
        _box('Tap 3 items on this page', 100, 475, 900, 505),
        _box('GO', 980, 450, 1040, 490),
    )
    roster = replace(
        enumerate_roster(frame, CATALOGUE, route=DiscoveryRoute.BOOST),
        surface_variant=Surface.BOOST_PAGE,
        routes_taken=(SurfaceRoute.SHORTCUT,),
    )
    context = _context_for(tmp_path, monkeypatch, roster, max_tasks=1)
    _seed_other_families(context, CATALOGUE, roster, keep={'coins_quiz', 'surprise_items'})

    def dispatch(_context: RunContext, _controller: Controller, entry: Any) -> EngineResult:
        _context.state.record(entry.key or '')
        return EngineResult('completed', 'progress_badge', 'the row moved', True, {'key': entry.key})

    monkeypatch.setattr(engine, '_dispatch_entry', dispatch)

    report = engine.run_once(context)

    rotation = _rotation(report)
    assert rotation['offered_unclaimed_families'] == ['surprise_items']
    assert rotation['no_more_rounds_families'] == []
    assert 'surprise_items' not in cast(list[str], rotation['unread_families'])
    assert report.status is RunStatus.BUDGET
    assert any(skip.key == 'surprise_items' and skip.reason == 'run budget' for skip in report.skipped)
    line = next(
        line
        for line in report.summary_path.read_text(encoding='utf-8').splitlines()
        if line.startswith('- **Rotation:**')
    )
    assert 'offered and unclaimed' in line
    assert 'no more rounds offered today' not in line
