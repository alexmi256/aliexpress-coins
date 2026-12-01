"""Issue #193: the sheet's claimed badge outranks the collector's own count.

Some 2026-11-30 claims were made by a supervisor driving the UI directly, so the
day state never learned about them. The next run still saw those families as
claimable-but-unseen because it trusted its dispatch counter over the claimed
rows the app itself drew. These tests replay that day's recorded sheet and pin
the three directions of the rule: a claimed row raises an undercount, a higher
stored count is never lowered, and a family absent from a complete sheet still
keeps the night open.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest

from aliexpress_coins.perception.ocr import RapidOcrEngine
from aliexpress_coins.runner import engine
from aliexpress_coins.runner.report import RunReport
from aliexpress_coins.runner.state import DailyStateStore
from aliexpress_coins.tasks.catalogue import TaskCatalogue, load_task_catalogue
from aliexpress_coins.tasks.discovery import Roster
from aliexpress_coins.tasks.surface import Surface
from tests.test_issue_181_withdrawal import CATALOGUE, _context_for
from tests.test_issue_189_new_cards import SHEET_BOTTOM, SHEET_TOP, _load, _union
from tests.test_runner_engine import CAPTURED_AT, _seed_other_families

ROOT = Path(__file__).resolve().parents[1]
CLAIMED = ('recently_viewed', 'search_for_what_you_love', 'shopping_credits_checkin')


@pytest.fixture(scope='module')
def catalogue() -> TaskCatalogue:
    return load_task_catalogue(ROOT / 'specs' / 'tasks.yaml')


@pytest.fixture(scope='module')
def today_sheet(catalogue: TaskCatalogue) -> Roster:
    """The two recorded 2026-11-30 frames, read as one complete union."""
    ocr = RapidOcrEngine()
    return _union({'top': _load(SHEET_TOP, ocr), 'bottom': _load(SHEET_BOTTOM, ocr)}, catalogue)


def _claimed_sheet(roster: Roster, keys: tuple[str, ...] = CLAIMED) -> Roster:
    """The same complete sheet with the named families drawn as claimed."""
    entries = tuple(
        replace(entry, action=None, claimed=True) if entry.key in keys else entry for entry in roster.entries
    )
    return replace(
        roster,
        entries=entries,
        surface_variant=Surface.BOOST_PAGE,
        scroll_count=2,
        scroll_attempts=2,
    )


def _rotation(report: RunReport) -> dict[str, Any]:
    assert report.roster is not None
    return cast(dict[str, Any], report.roster['rotation'])


@pytest.mark.slow
def test_a_day_whose_state_undercounts_closes_on_the_sheet_claimed_rows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    today_sheet: Roster,
) -> None:
    sheet = _claimed_sheet(today_sheet)
    context = _context_for(tmp_path, monkeypatch, sheet)
    _seed_other_families(context, CATALOGUE, sheet, keep=set(CLAIMED))

    report = engine.run_once(context)

    rotation = _rotation(report)
    assert rotation['unread_families'] == []
    assert set(CLAIMED) <= set(rotation['already_claimed_families'])
    assert rotation['reconciled_families'] == sorted(CLAIMED)
    assert report.night is not None
    assert report.night['outcome'] == 'exhausted'
    snapshot = context.state.snapshot()
    assert snapshot.completed_night is True
    for key in CLAIMED:
        assert snapshot.completions[key] == CATALOGUE.allowed_by_key(key).max_per_run

    line = next(
        line
        for line in report.summary_path.read_text(encoding='utf-8').splitlines()
        if line.startswith('- **Rotation:**')
    )
    assert "reconciled 3 families from the sheet's claimed badges" in line
    for key in CLAIMED:
        assert key in line
    assert 'claimable but unseen' not in line


@pytest.mark.slow
def test_a_blacklisted_family_that_appears_claimed_is_settled_and_unblocked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    today_sheet: Roster,
) -> None:
    sheet = _claimed_sheet(today_sheet)
    context = _context_for(tmp_path, monkeypatch, sheet)
    _seed_other_families(context, CATALOGUE, sheet, keep=set(CLAIMED))
    context.state.blacklist_task('search_for_what_you_love', 2)

    report = engine.run_once(context)

    snapshot = context.state.snapshot()
    assert snapshot.blacklist == {}
    assert report.blacklist == {}
    assert report.night is not None
    assert report.night['outcome'] == 'exhausted'
    assert snapshot.completed_night is True


@pytest.mark.slow
def test_a_claimable_family_absent_from_the_complete_sheet_still_keeps_the_night_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    today_sheet: Roster,
) -> None:
    sheet = _claimed_sheet(today_sheet)
    context = _context_for(tmp_path, monkeypatch, sheet)
    _seed_other_families(context, CATALOGUE, sheet, keep={*CLAIMED, 'surprise_items'})

    report = engine.run_once(context)

    rotation = _rotation(report)
    assert 'surprise_items' in rotation['unread_families']
    assert report.night is not None
    assert report.night['outcome'] == 'incomplete_roster'
    assert context.state.snapshot().completed_night is False


def test_reconciliation_only_raises_the_stored_count(tmp_path: Path, catalogue: TaskCatalogue) -> None:
    ocr = RapidOcrEngine()
    sheet = _claimed_sheet(_union({'top': _load(SHEET_TOP, ocr), 'bottom': _load(SHEET_BOTTOM, ocr)}, catalogue))
    state = DailyStateStore(tmp_path, clock=lambda: CAPTURED_AT)

    first = engine._reconcile_claimed_families(sheet, state, catalogue, engine.LOG)
    assert set(first) == set(CLAIMED)
    assert state.count('search_for_what_you_love') == catalogue.allowed_by_key('search_for_what_you_love').max_per_run

    # Device evidence is a lower bound: a stored count above the reading stands,
    # and already-reconciled families are not counted again.
    before = state.snapshot().completions
    assert engine._reconcile_claimed_families(sheet, state, catalogue, engine.LOG) == ()
    assert state.snapshot().completions == before


def test_a_family_the_state_marks_done_is_never_redispatched(
    today_sheet: Roster,
    catalogue: TaskCatalogue,
    tmp_path: Path,
) -> None:
    entry = next(candidate for candidate in today_sheet.entries if candidate.key == 'search_for_what_you_love')
    assert entry.dispatch_target is not None
    roster = replace(today_sheet, entries=(entry,))
    state = DailyStateStore(tmp_path, clock=lambda: CAPTURED_AT)
    state.reconcile_completion(
        'search_for_what_you_love', catalogue.allowed_by_key('search_for_what_you_love').max_per_run
    )

    assert engine._next_entry(roster, state, blocked=set()) is None
