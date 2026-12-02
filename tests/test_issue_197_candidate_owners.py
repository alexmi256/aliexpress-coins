"""Issue #197: an unattributed split settles only on refused candidate owners.

Run ``20261201T100728Z`` ended ``incomplete_roster`` because the ``Prize Land``
split shared one OCR box with ``Water your tree in Prize Land`` and the action
was never attributed to a row. Both titles are refused families, so the
withheld control can never dispatch; counting it as unfinished work kept a
fully claimed night open. The same split on an allowed container must keep
blocking, and an unrecognised title is unknown rather than refused.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest

from aliexpress_coins.perception.snapshot import Snapshot
from aliexpress_coins.runner import engine
from aliexpress_coins.runner.report import RunReport, RunStatus
from aliexpress_coins.runner.state import DailyStateStore, NightOutcome
from aliexpress_coins.tasks.catalogue import TaskCatalogue, load_task_catalogue
from aliexpress_coins.tasks.discovery import (
    Roster,
    RosterSplitFailure,
    _merge_frame_rosters,
    _split_owner_refused,
    enumerate_roster,
    merge_rosters,
)
from aliexpress_coins.tasks.surface import Surface
from tests.test_issue_185_unassigned_action import _browse_surprise_frame, _prize_land_frame
from tests.test_tasks_discovery import CATALOGUE_PATH, _box, _snapshot

FINISHED = datetime(2026, 12, 1, 10, 30, tzinfo=UTC)


def _refused_container_frame() -> Snapshot:
    """The recorded 2026-12-01 card: the title line is the refused container.

    ``Water your tree in Prize Land`` is one OCR box, so ``Prize Land`` is found
    inside the container title rather than beside it. No separate row keeps the
    action, which is why the failure has no ``attributed_to``.
    """
    return _snapshot(
        _box('Earn more coins', 100, 10, 500, 40),
        _box('Water your tree in Prize Land', 80, 1150, 700, 1190),
        _box('OD', 980, 1181, 1040, 1211),
        _box('now!', 80, 1195, 300, 1225),
        _box('+1', 700, 1195, 760, 1225),
    )


def _allowed_container_frame() -> Snapshot:
    """An unattributed split whose container resolves to an allowed family."""
    return _snapshot(
        _box('Earn more coins', 100, 10, 500, 40),
        _box('Browse surprise items Turn on notifications', 80, 1150, 700, 1190),
        _box('OD', 980, 1181, 1040, 1211),
        _box('now!', 80, 1195, 300, 1225),
        _box('+1', 700, 1195, 760, 1225),
    )


def _unknown_title_frame() -> Snapshot:
    """A split title that no catalogue rule recognises, on an allowed container."""
    return _snapshot(
        _box('Earn more coins', 100, 10, 500, 40),
        _box('Browse surprise items', 80, 1100, 700, 1140),
        _box('Tap 3 items on this page Prize Land', 80, 1150, 700, 1190),
        _box('GD', 980, 1181, 1040, 1211),
        _box('+1', 700, 1195, 760, 1225),
    )


@pytest.fixture(scope='module')
def catalogue() -> TaskCatalogue:
    return load_task_catalogue(CATALOGUE_PATH)


def _report(tmp_path: Path, roster: Roster) -> RunReport:
    report = RunReport(
        tmp_path, '20261201T100728Z', budget_seconds=1200.0, started_at=datetime(2026, 12, 1, 10, tzinfo=UTC)
    )
    report.roster = roster.as_dict()
    return report


def test_the_recorded_unattributed_split_on_a_refused_container_is_settled(
    catalogue: TaskCatalogue,
    tmp_path: Path,
) -> None:
    roster = enumerate_roster(_refused_container_frame(), catalogue)

    failure = roster.split_failures[0]
    assert failure.title == 'Prize Land'
    assert failure.container_title == 'Water your tree in Prize Land'
    assert failure.attributed_to is None
    assert failure.recovered is False
    assert failure.settled is True
    assert failure.settlement == 'settled_by_container'
    assert failure.blocking is False
    entry = roster.entries[0]
    assert entry.title == 'Water your tree in Prize Land'
    assert entry.denied is True
    assert entry.rule == 'currency_water'
    assert entry.action is None
    assert entry.dispatch_target is None
    assert roster.unassigned_action_count == 1
    assert roster.blocking_unassigned_action_count == 0
    assert roster.incomplete is False
    assert roster.warning is not None
    assert 'withheld on a refused container (settled)' in roster.warning
    assert 'not enumerated' not in roster.warning

    payload = roster.as_dict()
    failures = cast('list[dict[str, Any]]', payload['split_failures'])
    assert payload['unassigned_action_count'] == 1
    assert payload['blocking_unassigned_action_count'] == 0
    assert payload['incomplete'] is False
    assert failures[0]['settled'] is True
    assert failures[0]['settlement'] == 'settled_by_container'
    assert engine._roster_incomplete_without_rotation(payload) is False

    # The boost read's own completeness gate (``enumeration_complete``) is the
    # one that used to be false forever for a sheet showing this card.
    complete_read = replace(roster, surface_variant=Surface.BOOST_PAGE, scroll_attempts=1)
    assert complete_read.enumeration_complete is True

    state = DailyStateStore(tmp_path, clock=lambda: datetime(2026, 12, 1, 10, tzinfo=UTC))
    report = _report(tmp_path, roster)
    night = engine._night_record(report, state, catalogue, roster=roster)
    assert night.outcome is NightOutcome.EXHAUSTED
    report.night = night.as_dict()
    report.finish(RunStatus.COMPLETED, budget_used_seconds=96.8, finished_at=FINISHED)
    report.write()
    summary = report.summary_path.read_text(encoding='utf-8')
    assert '**Night:** complete' in summary
    assert 'withheld on a refused container (settled)' in summary
    assert 'the roster read was incomplete' not in summary


def test_the_settled_split_stays_settled_through_the_rotation_merge(catalogue: TaskCatalogue) -> None:
    roster = enumerate_roster(_refused_container_frame(), catalogue)
    clean = enumerate_roster(_snapshot(_box('Earn more coins', 100, 10, 500, 40)), catalogue)

    for merged in (
        merge_rosters(roster, clean),
        merge_rosters(clean, roster),
        _merge_frame_rosters((roster, clean)),
        _merge_frame_rosters((clean, roster)),
    ):
        failure = merged.split_failures[0]
        assert failure.title == 'Prize Land'
        assert failure.settled is True
        assert failure.settlement == 'settled_by_container'
        assert merged.unassigned_action_count == 1
        assert merged.blocking_unassigned_action_count == 0
        assert merged.incomplete is False
        assert merged.entries[0].action is None


def test_an_unattributed_split_on_an_allowed_container_still_blocks(catalogue: TaskCatalogue) -> None:
    roster = enumerate_roster(_allowed_container_frame(), catalogue)

    failure = roster.split_failures[0]
    assert failure.attributed_to is None
    assert failure.settled is False
    assert failure.settlement == 'blocking'
    assert failure.blocking is True
    assert roster.unassigned_action_count == 1
    assert roster.blocking_unassigned_action_count == 1
    assert roster.incomplete is True
    assert roster.entries[0].allowed is True
    assert roster.entries[0].action is None
    assert roster.entries[0].dispatch_target is None
    assert roster.warning is not None
    assert 'withheld on an allowed row (blocking)' in roster.warning
    assert 'not enumerated' in roster.warning

    payload = roster.as_dict()
    assert payload['blocking_unassigned_action_count'] == 1
    assert payload['incomplete'] is True
    assert engine._roster_incomplete_without_rotation(payload) is True


def test_an_unrecognised_split_title_on_an_allowed_container_still_blocks(catalogue: TaskCatalogue) -> None:
    # ``Prize Land`` is still a measured title, but this catalogue has no rule
    # for it: the default deny is unknown, never a refusal.
    without_prize_land = replace(
        catalogue,
        denied=tuple(rule for rule in catalogue.denied if rule.key != 'game_prize_land'),
    )
    roster = enumerate_roster(_unknown_title_frame(), without_prize_land)

    failure = roster.split_failures[0]
    assert failure.title == 'Prize Land'
    assert failure.container_title == 'Tap 3 items on this page Prize Land'
    assert failure.attributed_to == 'Browse surprise items'
    assert failure.settled is False
    assert failure.settlement == 'blocking'
    assert roster.blocking_unassigned_action_count == 1
    assert roster.incomplete is True
    assert roster.entries[0].action is None
    assert roster.entries[0].dispatch_target is None
    assert roster.warning is not None
    assert 'withheld from dispatch (blocking)' in roster.warning


def test_an_unrecognised_title_on_a_separately_allowed_container_still_blocks(
    catalogue: TaskCatalogue,
) -> None:
    allowed = enumerate_roster(_browse_surprise_frame(split=True), catalogue)
    failure = RosterSplitFailure(
        title='Mystery Bonus',
        container_title='Browse surprise items',
        row='Browse surprise items Mystery Bonus GD +1',
        recovered=False,
        detail="'Mystery Bonus' shares one OCR box with 'Browse surprise items'",
        owner_dispositions=(
            ('Mystery Bonus', None, False),
            ('Browse surprise items', 'surprise_items', True),
        ),
    )

    observed = replace(allowed, split_failures=(failure,))

    split = observed.split_failures[0]
    assert split.title == 'Mystery Bonus'
    assert split.container_title == 'Browse surprise items'
    assert split.settled is False
    assert split.settlement == 'blocking'
    assert observed.entries[0].title == 'Browse surprise items'
    assert observed.entries[0].allowed is True
    assert observed.entries[0].action is None
    assert observed.entries[0].dispatch_target is None
    assert observed.unassigned_action_count == 1
    assert observed.blocking_unassigned_action_count == 1
    assert observed.incomplete is True
    assert observed.warning is not None
    assert 'withheld on an allowed row (blocking)' in observed.warning


def test_the_two_settled_directions_are_reported_distinctly(catalogue: TaskCatalogue) -> None:
    unattributed = enumerate_roster(_refused_container_frame(), catalogue)
    attributed = enumerate_roster(_prize_land_frame(), catalogue)

    assert unattributed.split_failures[0].attributed_to is None
    assert unattributed.split_failures[0].settlement == 'settled_by_container'
    assert attributed.split_failures[0].attributed_to == 'Water to win a US $0.10 prize'
    assert attributed.split_failures[0].settlement == 'settled_by_attribution'

    assert unattributed.warning is not None
    assert attributed.warning is not None
    assert 'withheld on a refused container (settled)' in unattributed.warning
    assert 'found on' in attributed.warning
    assert 'withheld from dispatch (settled)' in attributed.warning

    payload = cast('dict[str, Any]', unattributed.as_dict())
    failures = cast('list[dict[str, Any]]', payload['split_failures'])
    assert failures[0]['settlement'] == 'settled_by_container'


def test_candidates_settled_by_the_day_state_also_settle_the_split(catalogue: TaskCatalogue) -> None:
    roster = enumerate_roster(_allowed_container_frame(), catalogue)
    assert roster.blocking_unassigned_action_count == 1

    # Both allowed candidate families are blacklisted/excluded for today. The
    # shared control can no longer belong to work this run may dispatch.
    failure = replace(roster.split_failures[0], attributed_key=None)
    reconciled = replace(
        roster,
        split_failures=(failure,),
        settled_families=('surprise_items', 'notifications'),
    )

    failure = reconciled.split_failures[0]
    assert failure.attributed_to is None
    assert failure.attributed_key is None
    assert failure.settled is True
    assert failure.settlement == 'settled_by_container'
    assert reconciled.blocking_unassigned_action_count == 0
    assert reconciled.incomplete is False
    assert reconciled.entries[0].action is None
    assert reconciled.warning is not None
    assert 'withheld on a refused container (settled)' in reconciled.warning


def test_a_split_on_the_surprise_row_still_blocks_when_its_title_is_allowed(catalogue: TaskCatalogue) -> None:
    roster = enumerate_roster(_browse_surprise_frame(split=True), catalogue)

    failure = roster.split_failures[0]
    assert failure.attributed_to == 'Browse surprise items'
    assert failure.settled is False
    assert failure.settlement == 'blocking'
    assert roster.blocking_unassigned_action_count == 1
    assert roster.incomplete is True
    assert roster.entries[0].action is None
    assert roster.entries[0].dispatch_target is None


def test_a_failure_without_a_container_title_settles_on_its_refused_title(
    catalogue: TaskCatalogue,
) -> None:
    roster = enumerate_roster(_browse_surprise_frame(split=True), catalogue)
    failure = RosterSplitFailure(
        title='Prize Land',
        container_title=None,
        row='Prize Land OD now! +1',
        recovered=False,
        detail="'Prize Land' shares one OCR box with its own title",
        owner_dispositions=(('Prize Land', 'game_prize_land', False),),
    )

    observed = replace(roster, split_failures=(failure,))

    split = observed.split_failures[0]
    assert split.container_title is None
    assert split.settled is True
    assert split.settlement == 'settled_by_title'
    assert observed.unassigned_action_count == 1
    assert observed.blocking_unassigned_action_count == 0
    assert observed.incomplete is False
    assert observed.entries[0].action is None
    assert observed.entries[0].dispatch_target is None
    assert observed.warning is not None
    assert 'withheld on a refused title (settled)' in observed.warning


def test_a_key_only_settlement_is_reported_as_attribution(catalogue: TaskCatalogue) -> None:
    roster = enumerate_roster(_browse_surprise_frame(split=True), catalogue)
    failure = replace(roster.split_failures[0], attributed_to=None)
    without_row = replace(
        roster,
        entries=(),
        split_failures=(failure,),
        settled_families=('surprise_items',),
    )

    split = without_row.split_failures[0]
    assert split.attributed_to is None
    assert split.attributed_key == 'surprise_items'
    assert split.settled is True
    assert split.settlement == 'settled_by_attribution'

    payload = cast('dict[str, Any]', without_row.as_dict())
    failures = cast('list[dict[str, Any]]', payload['split_failures'])
    assert failures[0]['settlement'] == 'settled_by_attribution'
    assert without_row.warning is not None
    assert "withheld for the settled family 'surprise_items' (settled)" in without_row.warning


def test_a_recovered_split_has_no_settlement_direction(catalogue: TaskCatalogue) -> None:
    snapshot = _snapshot(
        _box('Daily coins', 80, 1245, 500, 1290),
        _box('Worth C$0.01', 80, 1248, 400, 1292),
        _box('Search for what you love', 80, 1250, 700, 1295),
        _box('0/2', 900, 1235, 1000, 1280),
        _box('GO', 980, 1270, 1040, 1310),
    )
    roster = enumerate_roster(snapshot, catalogue)

    failure = roster.split_failures[0]
    assert failure.recovered is True
    assert failure.settlement is None
    payload = cast('dict[str, Any]', roster.as_dict())
    failures = cast('list[dict[str, Any]]', payload['split_failures'])
    assert failures[0]['settlement'] is None


@pytest.mark.parametrize(
    ('title', 'dispositions', 'settled', 'expected'),
    [
        ('Turn on notifications', {'turn on notifications': ('notifications', True)}, {'notifications'}, True),
        ('Turn on notifications', {'turn on notifications': ('notifications', True)}, set(), False),
        ('Mystery Bonus', {}, set(), False),
        ('Prize Land', {'prize land': ('game_prize_land', False)}, set(), True),
        ('Mystery Bonus', {'mystery bonus': (None, False)}, set(), False),
    ],
)
def test_each_candidate_state_is_refused_only_when_settled(
    title: str,
    dispositions: dict[str, tuple[str | None, bool]],
    settled: set[str],
    expected: bool,
) -> None:
    assert _split_owner_refused(title, None, {}, {}, dispositions, settled) is expected
