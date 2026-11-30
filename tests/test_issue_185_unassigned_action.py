"""Issue #185: the unassigned-action count must include split-failure orphans.

Run ``20261129T232533Z`` reported a ``Prize Land`` split failure saying its action
was left unassigned next to ``unassigned_action_count: 0``. The action had been
rejoined to its card's title row by ``merge_orphan_known_titles`` after the
failure was found, so the old row-text check missed it and the action stayed
dispatchable. The count now follows the action box itself, and a shared action
that lands on a differently titled row is named in the failure instead of being
silently attached.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from aliexpress_coins.perception.snapshot import Snapshot
from aliexpress_coins.runner.report import RunReport, RunStatus
from aliexpress_coins.tasks.catalogue import load_task_catalogue
from aliexpress_coins.tasks.discovery import (
    RosterSplitFailure,
    _merge_frame_rosters,
    enumerate_roster,
    merge_rosters,
)
from tests.test_tasks_discovery import CATALOGUE_PATH, _box, _snapshot


def _prize_land_frame() -> Snapshot:
    """The measured 2026-11-29 row: the subtitle box swallowed the tile name.

    The card title sits one line above its copy, which is exactly the taller-row
    shape ``merge_orphan_known_titles`` rejoins after ``_split_known_title_row``
    has already found the shared OCR box.
    """
    return _snapshot(
        _box('Earn more coins', 100, 10, 500, 40),
        _box('Water to win a US $0.10 prize', 80, 1100, 700, 1140),
        _box('Water your tree in Prize Land', 80, 1150, 700, 1190),
        _box('GD', 980, 1181, 1040, 1211),
        _box('now!', 80, 1195, 300, 1225),
        _box('+1', 700, 1195, 760, 1225),
    )


def test_the_prize_land_split_failure_counts_its_unassigned_action() -> None:
    roster = enumerate_roster(_prize_land_frame(), load_task_catalogue(CATALOGUE_PATH))

    assert roster.titles == ('Water to win a US $0.10 prize',)
    assert roster.visible_action_count == 1
    assert roster.unassigned_action_count == 1
    assert roster.blocking_unassigned_action_count == 0
    # The attributed row is refused by policy, so the withhold is evidence,
    # not unfinished work (#191).
    assert roster.incomplete is False
    entry = roster.entries[0]
    assert entry.action is None
    assert entry.dispatch_target is None
    failure = roster.split_failures[0]
    assert failure.title == 'Prize Land'
    assert failure.recovered is False
    assert failure.attributed_to == 'Water to win a US $0.10 prize'
    assert failure.settled is True
    assert failure.attribution == 'settled'
    assert 'found on' in failure.detail
    assert 'not enumerated' not in (roster.warning or '')
    assert 'found on' in (roster.warning or '')
    assert 'withheld from dispatch (settled)' in (roster.warning or '')


def _browse_surprise_frame(*, split: bool) -> Snapshot:
    """An allowed row whose copy may absorb a known task title in the same box."""
    copy = 'Tap 3 items on this page Turn on notifications' if split else 'Tap 3 items on this page'
    return _snapshot(
        _box('Earn more coins', 100, 10, 500, 40),
        _box('Browse surprise items', 80, 1100, 700, 1140),
        _box(copy, 80, 1150, 700, 1190),
        _box('GD', 980, 1181, 1040, 1211),
        _box('+1', 700, 1195, 760, 1225),
    )


def test_an_unrecovered_split_action_is_never_dispatchable_even_on_an_allowed_row() -> None:
    roster = enumerate_roster(_browse_surprise_frame(split=True), load_task_catalogue(CATALOGUE_PATH))

    entry = roster.entries[0]
    assert entry.title == 'Browse surprise items'
    assert entry.allowed is True
    # The allowed label cannot borrow the shared control: it has no action and
    # no dispatch target, so the orphan can never be tapped.
    assert entry.action is None
    assert entry.dispatch_target is None
    assert entry.dispatchable is False
    assert roster.dispatchable_entries == ()
    assert roster.unassigned_action_count == 1
    failure = roster.split_failures[0]
    assert failure.title == 'Turn on notifications'
    assert failure.recovered is False
    assert failure.attributed_to == 'Browse surprise items'


def test_a_constructed_roster_cannot_re_assign_the_withheld_action() -> None:
    clean = enumerate_roster(
        _snapshot(
            _box('Earn more coins', 100, 10, 500, 40),
            _box('Browse surprise items', 80, 1100, 700, 1140),
            _box('Tap 3 items on this page', 80, 1150, 700, 1190),
            _box('GD', 980, 1181, 1040, 1211),
        ),
        load_task_catalogue(CATALOGUE_PATH),
    )
    assert clean.entries[0].action is not None
    failure = RosterSplitFailure(
        title='Turn on notifications',
        container_title='Browse surprise items',
        row='Browse surprise items GD',
        recovered=False,
        detail='the shared control could not be assigned to its own card',
    )

    # A constructed or merged roster can add the action back from a sample that
    # read the row cleanly. The Roster guard re-checks its own rows, so the count
    # and the dispatch target still tell the same story as the failure.
    merged = replace(clean, split_failures=(failure,), unassigned_action_count=0)

    assert merged.split_failures[0].attributed_to == 'Browse surprise items'
    assert merged.entries[0].action is None
    assert merged.entries[0].dispatchable is False
    assert merged.unassigned_action_count == 1


def _quiz_family_frame(*, absorbed: bool) -> Snapshot:
    """The same ``coins_quiz`` family under two allowed surface labels."""
    if absorbed:
        return _snapshot(
            _box('Earn more coins', 100, 10, 500, 40),
            _box('Take the coins quiz', 80, 1100, 700, 1140),
            _box('Each correct answer grants you Turn on notifications', 80, 1150, 700, 1190),
            _box('GD', 980, 1181, 1040, 1211),
        )
    return _snapshot(
        _box('Earn more coins', 100, 10, 500, 40),
        _box('Each correct answer grants you', 80, 1100, 700, 1140),
        _box('GD', 980, 1131, 1040, 1161),
    )


def test_rotation_merge_withholds_a_label_variant_of_the_same_family() -> None:
    catalogue = load_task_catalogue(CATALOGUE_PATH)
    bad = enumerate_roster(_quiz_family_frame(absorbed=True), catalogue)
    good = enumerate_roster(_quiz_family_frame(absorbed=False), catalogue)
    assert bad.entries[0].key == good.entries[0].key == 'coins_quiz'
    assert bad.entries[0].action is None
    assert good.entries[0].action is not None

    merged_rosters = (merge_rosters(bad, good), merge_rosters(good, bad), _merge_frame_rosters((bad, good)))
    for merged in merged_rosters:
        assert len(merged.split_failures) == 1
        assert merged.unassigned_action_count == 1
        assert merged.incomplete is True
        quiz_rows = [entry for entry in merged.entries if entry.key == 'coins_quiz']
        assert quiz_rows
        assert all(entry.action is None and entry.dispatchable is False for entry in quiz_rows)


def test_casing_and_whitespace_variants_of_one_conflict_count_once() -> None:
    catalogue = load_task_catalogue(CATALOGUE_PATH)
    bad = enumerate_roster(_browse_surprise_frame(split=True), catalogue)
    failure = bad.split_failures[0]
    assert failure.container_title is not None
    variant = replace(failure, container_title=f'  {failure.container_title.upper()}  ')

    roster = replace(bad, split_failures=(failure, variant))
    assert len(roster.split_failures) == 1
    assert roster.unassigned_action_count == 1

    left = replace(bad, split_failures=(failure,))
    right = replace(bad, split_failures=(variant,))
    merged = _merge_frame_rosters((left, right))
    assert len(merged.split_failures) == 1
    assert merged.unassigned_action_count == 1


def test_rotation_merge_keeps_the_orphan_action_withheld_in_both_orders() -> None:
    catalogue = load_task_catalogue(CATALOGUE_PATH)
    bad = enumerate_roster(_browse_surprise_frame(split=True), catalogue)
    good = enumerate_roster(_browse_surprise_frame(split=False), catalogue)
    assert bad.entries[0].action is None
    assert good.entries[0].action is not None

    for merged in (merge_rosters(bad, good), merge_rosters(good, bad)):
        assert len(merged.split_failures) == 1
        assert merged.split_failures[0].recovered is False
        assert merged.entries[0].action is None
        assert merged.entries[0].dispatchable is False
        assert merged.unassigned_action_count == 1
        assert merged.incomplete is True

    # An accumulated roster with only a split failure is not an empty roster:
    # its failure and count must survive the merge even without a row.
    failure_only = replace(bad, entries=())
    merged = merge_rosters(failure_only, good)

    assert len(merged.split_failures) == 1
    assert merged.entries[0].action is None
    assert merged.unassigned_action_count == 1
    assert merged.incomplete is True


def test_frame_merge_deduplicates_ocr_row_variants_of_one_orphan() -> None:
    catalogue = load_task_catalogue(CATALOGUE_PATH)
    bad = enumerate_roster(_browse_surprise_frame(split=True), catalogue)
    failure = bad.split_failures[0]
    variant = replace(bad, split_failures=(replace(failure, row=f'{failure.row} OCR variant'),))

    merged = _merge_frame_rosters((bad, variant))

    assert len(merged.split_failures) == 1
    assert merged.unassigned_action_count == 1


def test_an_action_aware_split_overrides_a_recovered_cluster_reading(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot = _snapshot(
        _box('Earn more coins', 100, 10, 500, 40),
        _box('Browse surprise items', 80, 1100, 700, 1140),
        _box('GD', 980, 1120, 1040, 1150),
    )
    recovered = RosterSplitFailure(
        title='Prize Land',
        container_title='Water your tree in Prize Land',
        row='Water your tree in Prize Land GD',
        recovered=True,
        detail='the raw cluster thought the splitter separated it',
    )
    unrecovered = RosterSplitFailure(
        title='Prize Land',
        container_title='Water your tree in Prize Land',
        row='Water your tree in Prize Land GD',
        recovered=False,
        detail="'Prize Land' shares one OCR box with 'Water your tree in Prize Land'",
    )
    monkeypatch.setattr(
        'aliexpress_coins.tasks.discovery._cluster_split_failures',
        lambda *_args, **_kwargs: [recovered],
    )
    monkeypatch.setattr(
        'aliexpress_coins.tasks.discovery._split_known_title_row',
        lambda row, *_args: ((row,), unrecovered),
    )

    roster = enumerate_roster(snapshot, load_task_catalogue(CATALOGUE_PATH))

    # The stronger action-aware reading wins over the raw-cluster repair, even
    # though both name the same pair; it is what keeps the count honest.
    assert len(roster.split_failures) == 1
    assert roster.split_failures[0].recovered is False
    assert roster.split_failures[0].attributed_to == 'Browse surprise items'
    assert roster.unassigned_action_count == 1
    assert roster.entries[0].action is None
    assert roster.entries[0].dispatchable is False


def test_the_count_and_attribution_agree_between_run_json_and_the_summary(tmp_path: Path) -> None:
    roster = enumerate_roster(_prize_land_frame(), load_task_catalogue(CATALOGUE_PATH))
    report = RunReport(
        tmp_path,
        '20261129T232533Z',
        budget_seconds=1200.0,
        started_at=datetime(2026, 11, 29, 23, 25, 33, tzinfo=UTC),
    )
    report.roster = roster.as_dict()
    report.finish(
        RunStatus.COMPLETED,
        budget_used_seconds=1.0,
        finished_at=datetime(2026, 11, 29, 23, 26, 0, tzinfo=UTC),
    )
    report.write()

    payload = json.loads(report.json_path.read_text(encoding='utf-8'))
    summary = report.summary_path.read_text(encoding='utf-8')

    assert payload['roster']['unassigned_action_count'] == 1
    assert payload['roster']['blocking_unassigned_action_count'] == 0
    assert payload['roster']['split_failures'][0]['attributed_to'] == 'Water to win a US $0.10 prize'
    assert payload['roster']['split_failures'][0]['settled'] is True
    assert payload['roster']['split_failures'][0]['attribution'] == 'settled'
    assert '1 task action(s) were not enumerated' not in summary
    assert "shared action was found on the 'Water to win a US $0.10 prize' row" in summary
    assert 'withheld from dispatch (settled)' in summary
