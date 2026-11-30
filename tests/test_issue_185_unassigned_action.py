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
from aliexpress_coins.tasks.discovery import RosterSplitFailure, enumerate_roster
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
    assert roster.incomplete is True
    entry = roster.entries[0]
    assert entry.action is None
    assert entry.dispatch_target is None
    failure = roster.split_failures[0]
    assert failure.title == 'Prize Land'
    assert failure.recovered is False
    assert failure.attributed_to == 'Water to win a US $0.10 prize'
    assert 'found on' in failure.detail
    assert 'not enumerated' in (roster.warning or '')
    assert 'found on' in (roster.warning or '')
    assert 'withheld from dispatch' in (roster.warning or '')


def test_an_unrecovered_split_action_is_never_dispatchable_even_on_an_allowed_row() -> None:
    snapshot = _snapshot(
        _box('Earn more coins', 100, 10, 500, 40),
        _box('Browse surprise items', 80, 1100, 700, 1140),
        _box('Tap 3 items on this page Turn on notifications', 80, 1150, 700, 1190),
        _box('GD', 980, 1181, 1040, 1211),
        _box('+1', 700, 1195, 760, 1225),
    )

    roster = enumerate_roster(snapshot, load_task_catalogue(CATALOGUE_PATH))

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


def test_a_later_merge_cannot_re_assign_the_withheld_action() -> None:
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

    # A rotation merge can add the action back from a sample that read the row
    # cleanly. The Roster guard re-checks its own rows, so the count and the
    # dispatch target still tell the same story as the failure.
    merged = replace(clean, split_failures=(failure,), unassigned_action_count=0)

    assert merged.split_failures[0].attributed_to == 'Browse surprise items'
    assert merged.entries[0].action is None
    assert merged.entries[0].dispatchable is False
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
    assert payload['roster']['split_failures'][0]['attributed_to'] == 'Water to win a US $0.10 prize'
    assert '1 task action(s) were not enumerated' in summary
    assert "shared action was found on the 'Water to win a US $0.10 prize' row" in summary
