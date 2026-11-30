"""Issue #191: a split on a settled family is evidence, not a blocker.

Run ``20261130T222816Z`` claimed every allowed row and still called the night
open because a ``Prize Land`` split was withheld on the refused ``currency_water``
row. That row can never dispatch, so withholding the shared control is correct
but must not keep the roster incomplete. A split attributed to a row that is
still allowed and claimable remains a real hazard and must keep blocking.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest

from aliexpress_coins.runner import engine
from aliexpress_coins.runner.report import RunReport, RunStatus
from aliexpress_coins.runner.state import DailyStateStore, NightOutcome
from aliexpress_coins.tasks.catalogue import TaskCatalogue, load_task_catalogue
from aliexpress_coins.tasks.discovery import Roster, RosterSplitFailure, enumerate_roster
from tests.test_issue_185_unassigned_action import (
    _browse_surprise_frame,
    _prize_land_frame,
)
from tests.test_tasks_discovery import CAPTURED_AT, ROOT

CATALOGUE_PATH = ROOT / 'specs' / 'tasks.yaml'
FINISHED = datetime(2026, 11, 30, 22, 30, tzinfo=UTC)


@pytest.fixture(scope='module')
def catalogue() -> TaskCatalogue:
    return load_task_catalogue(CATALOGUE_PATH)


def _report(tmp_path: Path, roster: Roster) -> RunReport:
    report = RunReport(tmp_path, '20261130T222816Z', budget_seconds=1200.0, started_at=CAPTURED_AT)
    report.roster = roster.as_dict()
    return report


def test_the_recorded_prize_land_split_no_longer_keeps_the_night_open(
    catalogue: TaskCatalogue,
    tmp_path: Path,
) -> None:
    roster = enumerate_roster(_prize_land_frame(), catalogue)

    attributed = roster.entries[0]
    assert attributed.title == 'Water to win a US $0.10 prize'
    assert attributed.denied is True
    assert attributed.rule == 'currency_water'
    failure = roster.split_failures[0]
    assert failure.title == 'Prize Land'
    assert failure.attributed_to == 'Water to win a US $0.10 prize'
    assert failure.settled is True
    assert failure.attribution == 'settled'
    assert roster.unassigned_action_count == 1
    assert roster.blocking_unassigned_action_count == 0
    assert roster.incomplete is False
    assert roster.warning is not None
    assert 'withheld from dispatch (settled)' in roster.warning
    assert 'not enumerated' not in roster.warning
    assert roster.entries[0].action is None
    assert roster.entries[0].dispatch_target is None

    payload = roster.as_dict()
    failures = cast('list[dict[str, Any]]', payload['split_failures'])
    assert payload['incomplete'] is False
    assert payload['unassigned_action_count'] == 1
    assert payload['blocking_unassigned_action_count'] == 0
    assert failures[0]['settled'] is True
    assert failures[0]['attribution'] == 'settled'
    assert engine._roster_incomplete_without_rotation(payload) is False

    state = DailyStateStore(tmp_path, clock=lambda: CAPTURED_AT)
    report = _report(tmp_path, roster)
    night = engine._night_record(report, state, catalogue, roster=roster)
    assert night.outcome is NightOutcome.EXHAUSTED
    report.night = night.as_dict()
    report.finish(RunStatus.COMPLETED, budget_used_seconds=96.8, finished_at=FINISHED)
    report.write()
    summary = report.summary_path.read_text(encoding='utf-8')
    assert '**Night:** complete' in summary
    assert 'withheld from dispatch (settled)' in summary
    assert 'the roster read was incomplete' not in summary


def test_a_split_on_an_allowed_row_still_keeps_the_night_open(
    catalogue: TaskCatalogue,
    tmp_path: Path,
) -> None:
    roster = enumerate_roster(_browse_surprise_frame(split=True), catalogue)

    failure = roster.split_failures[0]
    assert failure.attributed_to == 'Browse surprise items'
    assert failure.settled is False
    assert failure.attribution == 'blocking'
    assert failure.blocking is True
    assert roster.unassigned_action_count == 1
    assert roster.blocking_unassigned_action_count == 1
    assert roster.incomplete is True
    assert roster.warning is not None
    assert 'withheld from dispatch (blocking)' in roster.warning
    assert 'not enumerated' in roster.warning
    assert roster.entries[0].action is None
    assert roster.entries[0].dispatch_target is None

    payload = roster.as_dict()
    failures = cast('list[dict[str, Any]]', payload['split_failures'])
    assert payload['incomplete'] is True
    assert payload['blocking_unassigned_action_count'] == 1
    assert failures[0]['settled'] is False
    assert failures[0]['attribution'] == 'blocking'
    assert engine._roster_incomplete_without_rotation(payload) is True

    state = DailyStateStore(tmp_path, clock=lambda: CAPTURED_AT)
    night = engine._night_record(_report(tmp_path, roster), state, catalogue, roster=roster)
    assert night.outcome is NightOutcome.INCOMPLETE_ROSTER


def test_a_blacklisted_attributed_row_settles_the_split(
    catalogue: TaskCatalogue,
    tmp_path: Path,
) -> None:
    roster = enumerate_roster(_browse_surprise_frame(split=True), catalogue)
    assert roster.incomplete is True

    state = DailyStateStore(tmp_path, clock=lambda: CAPTURED_AT)
    state.blacklist_task('surprise_items', 2)
    reconciled = engine._with_settled_families(roster, state, catalogue)

    assert 'surprise_items' in reconciled.settled_families
    assert reconciled.split_failures[0].settled is True
    assert reconciled.incomplete is False
    assert reconciled.entries[0].action is None
    assert reconciled.entries[0].dispatch_target is None


def test_a_daily_limit_or_claimed_row_settles_the_split(
    catalogue: TaskCatalogue,
    tmp_path: Path,
) -> None:
    roster = enumerate_roster(_browse_surprise_frame(split=True), catalogue)

    state = DailyStateStore(tmp_path, clock=lambda: CAPTURED_AT)
    state.record('surprise_items')
    state.record('surprise_items')
    at_limit = engine._with_settled_families(roster, state, catalogue)
    assert at_limit.split_failures[0].settled is True
    assert at_limit.incomplete is False

    claimed = replace(roster, entries=tuple(replace(entry, claimed=True) for entry in roster.entries))
    assert claimed.split_failures[0].settled is True
    assert claimed.incomplete is False


def test_a_settled_attribution_without_its_row_uses_the_stable_key(catalogue: TaskCatalogue) -> None:
    roster = enumerate_roster(_browse_surprise_frame(split=True), catalogue)
    failure = roster.split_failures[0]
    # A merged/failure-only roster may name the family without retaining the
    # attributed row; the catalogue key is the stable settlement identity.
    without_row = replace(
        roster,
        entries=(),
        split_failures=(replace(failure, attributed_to=None),),
        settled_families=('surprise_items',),
    )

    assert without_row.split_failures[0].settled is True
    assert without_row.incomplete is False


def test_a_recovered_failure_is_never_marked_settled(catalogue: TaskCatalogue) -> None:
    roster = enumerate_roster(_browse_surprise_frame(split=False), catalogue)
    failure = RosterSplitFailure(
        title='Turn on notifications',
        container_title='Browse surprise items',
        row='Browse surprise items Turn on notifications',
        recovered=True,
        detail='the split was repaired',
        attributed_to='Browse surprise items',
        settled=True,
    )
    roster = replace(roster, split_failures=(failure,))

    assert roster.split_failures[0].recovered is True
    assert roster.split_failures[0].settled is False
    assert roster.split_failures[0].attribution is None
    assert roster.incomplete is False


def test_an_old_payload_subtracts_only_its_settled_orphans() -> None:
    settled = {
        'surface_variant': 'boost_page',
        'split_failures': [{'title': 'Prize Land', 'recovered': False, 'settled': True}],
        'unassigned_action_count': 1,
    }
    blocking = {
        'surface_variant': 'boost_page',
        'split_failures': [{'title': 'Turn on notifications', 'recovered': False, 'settled': False}],
        'unassigned_action_count': 1,
    }

    assert engine._roster_incomplete_without_rotation(settled) is False
    assert engine._roster_incomplete_without_rotation(blocking) is True
