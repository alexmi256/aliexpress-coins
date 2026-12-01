"""Issue #195: a mid-render card may not settle a family.

Run ``20261201T100728Z`` recorded ``recently_viewed`` on the boost sheet as
``action:null, badge:null, claimed:true`` the instant it was added, then saw a
live ``GO`` on the very next sample. The card had painted its title and
subtitle but not its control, so the absent action was never evidence of a
claim. These tests replay that shape without a device and pin the rule in both
directions: a missing control is not a claim, a drawn marker or two settled
samples are, and a live action outranks either at merge and reconcile time.
"""

from __future__ import annotations

import os
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest

from aliexpress_coins.control.controller import Controller
from aliexpress_coins.control.popups import PopupCorpus, load_popup_corpus
from aliexpress_coins.runner import engine
from aliexpress_coins.runner.engine import EngineResult, RunContext
from aliexpress_coins.runner.errors import StateWriteError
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
RECENTLY_VIEWED = 'Browse recently viewed items'
MID_RENDER_SUBTITLE = 'Coins deal on viewed, in-cart'


def _boost_frame(*, action: str | None = None, marker: str | None = None) -> Any:
    """One boost card, optionally with a painted control or a drawn mark."""
    boxes = [
        _box('Coins boost', 52, 467, 420, 543),
        _box(RECENTLY_VIEWED, 247, 1420, 834, 1473),
        _box(MID_RENDER_SUBTITLE, 248, 1503, 771, 1549),
        _box('items', 243, 1554, 359, 1604),
    ]
    if action is not None:
        boxes.append(_box(action, 964, 1531, 1050, 1591))
    if marker is not None:
        boxes.append(_box(marker, 964, 1531, 1050, 1591))
    return _snapshot(*boxes)


def _boost_roster(frame: Any) -> Roster:
    return replace(
        enumerate_roster(frame, CATALOGUE, route=DiscoveryRoute.BOOST),
        surface_variant=Surface.BOOST_PAGE,
        routes_taken=(SurfaceRoute.SHORTCUT,),
        scroll_count=2,
        scroll_attempts=2,
    )


def test_the_recorded_mid_render_card_is_not_a_claim_and_does_not_settle(
    tmp_path: Path,
) -> None:
    frame = _boost_frame()
    roster = _boost_roster(frame)
    entry = next(candidate for candidate in roster.entries if candidate.key == 'recently_viewed')

    assert entry.title == RECENTLY_VIEWED
    assert MID_RENDER_SUBTITLE in ' '.join(box.text for box in frame.boxes)
    assert entry.action is None
    assert entry.claimed is False
    assert entry.claim_samples == 1

    state = DailyStateStore(tmp_path, clock=lambda: CAPTURED_AT)
    assert engine._reconcile_claimed_families(roster, state, CATALOGUE, engine.LOG) == ()
    assert state.count('recently_viewed') == 0


def test_the_same_card_with_a_painted_action_stays_dispatchable() -> None:
    roster = _boost_roster(_boost_frame(action='GD'))
    entry = next(candidate for candidate in roster.entries if candidate.key == 'recently_viewed')

    assert entry.allowed is True
    assert entry.claimed is False
    assert entry.dispatch_target is not None
    assert entry.dispatch_target.text == 'GD'


def test_a_drawn_marker_is_positive_evidence_and_two_samples_confirm_a_card() -> None:
    marked = _boost_roster(_boost_frame(marker='✓'))
    marked_entry = next(candidate for candidate in marked.entries if candidate.key == 'recently_viewed')
    assert marked_entry.claimed is True

    first = _boost_roster(_boost_frame())
    second = _boost_roster(_boost_frame())
    assert first.entries[0].claimed is False
    confirmed = merge_rosters(first, second)
    confirmed_entry = next(candidate for candidate in confirmed.entries if candidate.key == 'recently_viewed')
    assert confirmed_entry.claimed is True


def test_a_live_action_outranks_a_claim_at_merge_and_withdraws_its_settlement(
    tmp_path: Path,
) -> None:
    claimed = _boost_roster(_boost_frame(marker='✓'))
    live = _boost_roster(_boost_frame(action='OD'))
    state = DailyStateStore(tmp_path, clock=lambda: CAPTURED_AT)

    # Sample N settles the family from a drawn claim.
    assert engine._reconcile_claimed_families(claimed, state, CATALOGUE, engine.LOG) == ('recently_viewed',)
    assert state.count('recently_viewed') == 1

    # The very next sample paints a live action. The union keeps the action,
    # the stored settlement is withdrawn, and the family is still claimable.
    merged = merge_rosters(claimed, live)
    entry = next(candidate for candidate in merged.entries if candidate.key == 'recently_viewed')
    assert entry.claimed is False
    assert entry.dispatch_target is not None
    assert 'recently_viewed' in engine._offered_unclaimed_keys(merged, CATALOGUE, state, {})

    assert engine._reconcile_claimed_families(merged, state, CATALOGUE, engine.LOG, sample=2) == ()
    assert state.count('recently_viewed') == 0
    assert 'recently_viewed' in engine._offered_unclaimed_keys(merged, CATALOGUE, state, {})


def test_a_withdrawn_settlement_restores_the_count_and_the_blacklist(tmp_path: Path) -> None:
    state = DailyStateStore(tmp_path, clock=lambda: CAPTURED_AT)
    state.blacklist_task('recently_viewed', 2)

    assert state.reconcile_completion('recently_viewed', 1) == 1
    assert state.is_sheet_settlement('recently_viewed') is True
    assert state.blacklist_attempts('recently_viewed') is None

    assert state.withdraw_reconciled_completion('recently_viewed') == 0
    assert state.count('recently_viewed') == 0
    assert state.blacklist_attempts('recently_viewed') == 2
    assert state.is_sheet_settlement('recently_viewed') is False
    # A second withdrawal has no settlement left to undo and never lowers an
    # ordinary recorded completion.
    assert state.withdraw_reconciled_completion('recently_viewed') == 0


def test_a_real_completion_replaces_the_sheet_provenance(tmp_path: Path) -> None:
    state = DailyStateStore(tmp_path, clock=lambda: CAPTURED_AT)
    assert state.reconcile_completion('coins_quiz', 1) == 1
    assert state.is_sheet_settlement('coins_quiz') is True

    assert state.record('coins_quiz') == 2

    assert state.is_sheet_settlement('coins_quiz') is False
    assert state.withdraw_reconciled_completion('coins_quiz') == 2


def test_the_report_never_calls_a_live_offer_already_claimed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    claimed = _boost_roster(_boost_frame(marker='✓'))
    live = _boost_roster(
        replace(
            _boost_frame(action='GO'),
            boxes=(
                *_boost_frame(action='GO').boxes,
                _box('Take the coins quiz', 247, 1700, 834, 1753),
                _box('GO', 964, 1710, 1050, 1760),
            ),
        )
    )
    _surface(monkeypatch, claimed, _boost_frame(marker='✓'))
    context = _context(
        tmp_path,
        capture=_Capture(_boost_frame(marker='✓'), _coin_frame()),
        catalogue=CATALOGUE,
        corpus=CORPUS,
        max_tasks=1,
    )
    scripted = _ScriptedObserver(claimed, [_observation(index, live) for index in range(1, 8)])
    monkeypatch.setattr(engine, '_observe', lambda *args, **kwargs: scripted.observe())
    context.observer = cast(Any, scripted)
    _seed_other_families(context, CATALOGUE, claimed, keep={'recently_viewed', 'coins_quiz'})

    def dispatch(_context: RunContext, _controller: Controller, entry: Any) -> EngineResult:
        _context.state.record(entry.key or '')
        return EngineResult('completed', 'progress_badge', 'the row moved', True, {'key': entry.key})

    monkeypatch.setattr(engine, '_dispatch_entry', dispatch)

    report = engine.run_once(context)

    rotation = cast(dict[str, Any], cast(dict[str, Any], report.roster)['rotation'])
    assert context.state.count('recently_viewed') == 0
    assert 'recently_viewed' in cast(list[str], rotation['offered_unclaimed_families'])
    assert 'recently_viewed' not in cast(list[str], rotation['already_claimed_families'])
    assert rotation['withdrawn_families'] == ['recently_viewed']
    line = next(
        line
        for line in report.summary_path.read_text(encoding='utf-8').splitlines()
        if line.startswith('- **Rotation:**')
    )
    assert 'offered and unclaimed' in line
    assert 'recently_viewed' in line
    assert 'already claimed today, so absent as expected: recently_viewed' not in line
    assert 'withdrew 1 sheet settlement' in line


def test_a_sheet_settlement_is_remembered_and_only_this_process_can_undo_it(
    tmp_path: Path,
) -> None:
    state = DailyStateStore(tmp_path, clock=lambda: CAPTURED_AT)
    state.blacklist_task('recently_viewed', 2)
    assert state.reconcile_completion('recently_viewed', 1) == 1
    assert state.is_sheet_settlement('recently_viewed') is True

    assert state.withdraw_reconciled_completion('recently_viewed') == 0
    assert state.count('recently_viewed') == 0
    assert state.is_sheet_settlement('recently_viewed') is False
    # The raise had cleared the collector's own failure streak; withdrawing it
    # restores that evidence instead of silently losing it.
    assert state.blacklist_attempts('recently_viewed') == 2
    # A second withdrawal has nothing to undo.
    assert state.withdraw_reconciled_completion('recently_viewed') == 0

    # An ordinary recorded completion is never lowered by the correction path.
    state.record('recently_viewed')
    assert state.withdraw_reconciled_completion('recently_viewed') == 1
    assert state.count('recently_viewed') == 1


def test_reconciling_a_partly_completed_family_restores_its_previous_count(
    tmp_path: Path,
) -> None:
    state = DailyStateStore(tmp_path, clock=lambda: CAPTURED_AT)
    state.record('sponsored_items')
    state.record('sponsored_items')
    assert state.reconcile_completion('sponsored_items', 6) == 6
    assert state.is_sheet_settlement('sponsored_items') is True

    assert state.withdraw_reconciled_completion('sponsored_items') == 2
    assert state.count('sponsored_items') == 2


def test_reloading_the_state_forgets_an_uncommitted_sheet_settlement(
    tmp_path: Path,
) -> None:
    state = DailyStateStore(tmp_path, clock=lambda: CAPTURED_AT)
    state.reconcile_completion('recently_viewed', 1)
    assert state.is_sheet_settlement('recently_viewed') is True

    state.reload()

    assert state.is_sheet_settlement('recently_viewed') is False
    assert state.count('recently_viewed') == 1


def test_a_failed_withdrawal_leaves_the_settlement_and_does_not_mask_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = DailyStateStore(tmp_path, clock=lambda: CAPTURED_AT)
    state.reconcile_completion('recently_viewed', 1)
    live = _boost_roster(_boost_frame(action='GO'))

    def fail(_key: str) -> int:
        raise OSError('state volume is read-only')

    monkeypatch.setattr(state, 'withdraw_reconciled_completion', fail)

    # Reconcile still reports no new raise for a live family; the failed
    # correction is logged and leaves the count for the operator to see.
    assert engine._reconcile_claimed_families(live, state, CATALOGUE, engine.LOG, sample=2) == ()
    assert state.count('recently_viewed') == 1
    assert engine._withdraw_refuted_settlements({'recently_viewed'}, {'recently_viewed'}, state, engine.LOG) == ()
    assert engine._live_action_keys(None) == set()

    # A state double without the correction method is tolerated, not fatal.
    class _WithoutWithdrawal:
        def is_sheet_settlement(self, _key: str) -> bool:
            return True

    assert (
        engine._withdraw_refuted_settlements(
            {'recently_viewed'}, {'recently_viewed'}, cast(Any, _WithoutWithdrawal()), engine.LOG
        )
        == ()
    )


def test_a_withdrawal_correction_is_named_in_the_engine_log(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    state = DailyStateStore(tmp_path, clock=lambda: CAPTURED_AT)
    claim = _boost_roster(_boost_frame(marker='✓'))
    live = _boost_roster(_boost_frame(action='GO'))
    assert engine._reconcile_claimed_families(claim, state, CATALOGUE, engine.LOG, sample=1) == ('recently_viewed',)

    with caplog.at_level('WARNING'):
        assert engine._reconcile_claimed_families(live, state, CATALOGUE, engine.LOG, sample=2) == ()

    assert '"event":"family_settlement_withdrawn"' in caplog.text
    assert '"key":"recently_viewed"' in caplog.text
    assert '"sample":2' in caplog.text


def test_a_low_confidence_marker_is_not_positive_claim_evidence() -> None:
    frame = _boost_frame()
    low = replace(_box('✓', 964, 1531, 1050, 1591), score=0.1)
    roster = _boost_roster(replace(frame, boxes=(*frame.boxes, low)))
    entry = next(candidate for candidate in roster.entries if candidate.key == 'recently_viewed')

    assert entry.claimed is False
    assert entry.claim_samples == 1


def test_the_withdrawal_helper_reverses_a_sheet_settlement(tmp_path: Path) -> None:
    state = DailyStateStore(tmp_path, clock=lambda: CAPTURED_AT)
    assert state.reconcile_completion('recently_viewed', 1) == 1

    assert engine._withdraw_refuted_settlements(
        {'recently_viewed'}, {'recently_viewed'}, state, engine.LOG, sample=2
    ) == ('recently_viewed',)
    assert state.count('recently_viewed') == 0
    assert state.is_sheet_settlement('recently_viewed') is False


def test_two_actionless_samples_do_not_confirm_an_incomplete_counter(
    tmp_path: Path,
) -> None:
    frame = _snapshot(
        _box('Coins boost', 52, 467, 420, 543),
        _box('Explore sponsored items', 247, 1420, 834, 1473),
        _box('0/6', 964, 1425, 1050, 1470),
        _box('Browse, shop and save', 248, 1503, 771, 1549),
    )
    first = _boost_roster(frame)
    second = _boost_roster(frame)
    merged = merge_rosters(first, second)
    entry = next(candidate for candidate in merged.entries if candidate.key == 'sponsored_items')

    assert entry.claimed is False
    state = DailyStateStore(tmp_path, clock=lambda: CAPTURED_AT)
    assert engine._reconcile_claimed_families(merged, state, CATALOGUE, engine.LOG) == ()
    assert state.count('sponsored_items') == 0


def test_a_low_confidence_completed_badge_is_not_positive_claim_evidence() -> None:
    frame = _boost_frame()
    high = _box('6/6', 964, 1425, 1050, 1470)
    low = replace(high, score=0.1)
    high_roster = _boost_roster(replace(frame, boxes=(*frame.boxes, high)))
    low_roster = _boost_roster(replace(frame, boxes=(*frame.boxes, low)))

    high_entry = next(candidate for candidate in high_roster.entries if candidate.key == 'recently_viewed')
    low_entry = next(candidate for candidate in low_roster.entries if candidate.key == 'recently_viewed')
    assert high_entry.claimed is True
    assert low_entry.claimed is False
    assert low_entry.claim_samples == 1


def test_a_merged_live_action_is_still_offered_after_a_later_actionless_sample(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    claimed = _boost_roster(_boost_frame(marker='✓'))
    live = _boost_roster(_boost_frame(action='GO'))
    candidate = _boost_roster(_boost_frame())
    _surface(monkeypatch, claimed, _boost_frame(marker='✓'))
    context = _context(
        tmp_path,
        capture=_Capture(_boost_frame(marker='✓'), _coin_frame()),
        catalogue=CATALOGUE,
        corpus=CORPUS,
        max_tasks=1,
    )
    scripted = _ScriptedObserver(
        claimed,
        [_observation(1, live), *(_observation(index, candidate) for index in range(2, 8))],
    )
    monkeypatch.setattr(engine, '_observe', lambda *args, **kwargs: scripted.observe())
    context.observer = cast(Any, scripted)
    _seed_other_families(context, CATALOGUE, claimed, keep={'recently_viewed'})

    def dispatch(_context: RunContext, _controller: Controller, entry: Any) -> EngineResult:
        return EngineResult('completed', 'test', 'not recorded', True, {'key': entry.key})

    monkeypatch.setattr(engine, '_dispatch_entry', dispatch)

    report = engine.run_once(context)

    rotation = cast(dict[str, Any], cast(dict[str, Any], report.roster)['rotation'])
    assert context.state.count('recently_viewed') == 0
    assert 'recently_viewed' in cast(list[str], rotation['offered_unclaimed_families'])
    assert 'recently_viewed' not in cast(list[str], rotation['already_claimed_families'])
    assert rotation['withdrawn_families'] == ['recently_viewed']


def test_a_failed_write_keeps_the_settlement_provenance_until_it_can_be_undone(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = DailyStateStore(tmp_path, clock=lambda: CAPTURED_AT)
    assert state.reconcile_completion('recently_viewed', 1) == 1
    original_replace = os.replace

    def broken_replace(_source: object, _target: object) -> None:
        raise OSError('disk full')

    monkeypatch.setattr(os, 'replace', broken_replace)
    with pytest.raises(StateWriteError, match='disk full'):
        state.record('recently_viewed')
    assert state.count('recently_viewed') == 1
    assert state.is_sheet_settlement('recently_viewed') is True

    with pytest.raises(StateWriteError, match='disk full'):
        state.withdraw_reconciled_completion('recently_viewed')
    assert state.count('recently_viewed') == 1
    assert state.is_sheet_settlement('recently_viewed') is True

    monkeypatch.setattr(os, 'replace', original_replace)
    assert state.withdraw_reconciled_completion('recently_viewed') == 0
    assert state.is_sheet_settlement('recently_viewed') is False


def test_a_withdrawal_that_changes_nothing_still_clears_the_provenance(tmp_path: Path) -> None:
    state = DailyStateStore(tmp_path, clock=lambda: CAPTURED_AT)
    assert state.reconcile_completion('sponsored_items', 6) == 6
    # A correction to the same stored count needs no write, but the provenance
    # is still consumed so a later completion is not mistaken for a settlement.
    state._sheet_reconciled['sponsored_items'] = 6

    assert state.withdraw_reconciled_completion('sponsored_items') == 6
    assert state.is_sheet_settlement('sponsored_items') is False
