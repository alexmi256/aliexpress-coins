"""Unknown earn-sheet cards: reconstruction, timed inference and capture (#220).

The frames are hand-built from the measured card geometry; no test reaches a
device. The four rows from today's roster are represented directly: two
fragments, one unknown title, and one duration that states a timed visit.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from pathlib import Path

import pytest
from PIL import Image

from aliexpress_coins.perception.artifacts import ArtifactStore
from aliexpress_coins.perception.geometry import DeviceGeometry
from aliexpress_coins.perception.snapshot import Snapshot, TextBox
from aliexpress_coins.runner.engine import _record_unrecognised_tasks
from aliexpress_coins.runner.report import RunReport, RunStatus
from aliexpress_coins.tasks.catalogue import (
    TIMED_VISIT_KEY,
    TIMED_VISIT_MARGIN_SECONDS,
    TaskCatalogue,
    TaskCategory,
    find_task_duration,
    infer_timed_visit,
    load_task_catalogue,
)
from aliexpress_coins.tasks.discovery import (
    INFERRED_TIMED_KEY,
    Roster,
    enumerate_roster,
    infer_timed_decision,
    infer_timed_task,
)
from aliexpress_coins.tasks.dispatch import DispatchGate

ROOT = Path(__file__).resolve().parents[1]
CATALOGUE_PATH = ROOT / 'specs' / 'tasks.yaml'
CAPTURED_AT = datetime(2026, 12, 4, 10, 0, tzinfo=UTC)


def _box(text: str, left: float, top: float, right: float, bottom: float, score: float = 0.99) -> TextBox:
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


def _card(*lines: tuple[str, float], action: str = 'GO', badge: str | None = None) -> Snapshot:
    """A card with stacked title lines above its control."""
    boxes: list[TextBox] = []
    for index, (text, top) in enumerate(lines):
        boxes.append(_box(text, 80, top, 700, top + 40))
        if index == 0 and badge is not None:
            boxes.append(_box(badge, 880, top, 980, top + 30))
    boxes.append(_box(action, 980, lines[-1][1] + 10, 1040, lines[-1][1] + 40))
    return _snapshot(*boxes)


@pytest.fixture(scope='module')
def catalogue() -> TaskCatalogue:
    return load_task_catalogue(CATALOGUE_PATH)


@pytest.mark.parametrize(
    ('lines', 'title', 'fragments'),
    [
        (
            (('View your Coins Savings', 100.0), ('Recap"', 150.0)),
            'View your Coins Savings Recap',
            ('View your Coins Savings', 'Recap"'),
        ),
        (
            (('Coupons & shopping credits', 100.0), ('for you!', 150.0)),
            'Coupons & shopping credits for you!',
            ('Coupons & shopping credits', 'for you!'),
        ),
    ],
)
def test_a_tail_fragment_is_reconstructed_from_the_card(
    catalogue: TaskCatalogue,
    lines: tuple[tuple[str, float], ...],
    title: str,
    fragments: tuple[str, ...],
) -> None:
    roster = enumerate_roster(_card(*lines), catalogue)

    assert roster.titles == (title,)
    entry = roster.entries[0]
    assert entry.unrecognised
    assert entry.reconstructed
    assert entry.label_fragments == fragments
    assert entry.card_box is not None
    assert entry.unrecognised_task() is not None
    assert roster.unknown_families == (title,)


def test_a_wrapped_known_title_rejoins_before_matching(catalogue: TaskCatalogue) -> None:
    frame = _snapshot(
        _box('Explore sponsored', 80, 100, 700, 140),
        _box('items', 80, 150, 300, 190),
        _box('GO', 980, 160, 1040, 190),
    )

    roster = enumerate_roster(frame, catalogue)

    entry = roster.entries[0]
    assert entry.title == 'Explore sponsored items'
    assert entry.key == 'sponsored_items'
    assert entry.reconstructed
    assert entry.label_fragments == ('Explore sponsored', 'items')
    assert entry.subtitle is None


def test_a_complete_unknown_title_is_not_joined_to_its_subtitle(catalogue: TaskCatalogue) -> None:
    frame = _snapshot(
        _box('Invent a new task', 80, 100, 700, 140),
        _box('Try the mystery box', 80, 150, 700, 190),
        _box('GO', 980, 160, 1040, 190),
    )

    roster = enumerate_roster(frame, catalogue)

    entry = roster.entries[0]
    assert entry.title == 'Invent a new task'
    assert entry.subtitle == 'Try the mystery box'
    assert entry.reconstructed is False


@pytest.mark.parametrize('duration', ['15s', '15 sec', '15 seconds', '15secs'])
def test_a_duration_row_becomes_a_verified_timed_visit(
    catalogue: TaskCatalogue,
    duration: str,
) -> None:
    title = f'Browse this page for {duration} to earn'
    roster = enumerate_roster(_card((title, 100.0)), catalogue)

    entry = roster.entries[0]
    assert entry.inferred
    assert entry.allowed
    assert entry.key is not None
    assert entry.key.startswith(INFERRED_TIMED_KEY)
    assert entry.category is TaskCategory.BROWSE_WAIT
    assert entry.spec is not None
    assert entry.spec.wait_seconds == 15.0 + TIMED_VISIT_MARGIN_SECONDS
    assert entry.rule == entry.key
    assert entry.dispatch_target is not None
    assert entry.unrecognised is False
    assert roster.unrecognised_tasks == ()

    authorized = DispatchGate(catalogue, surface='boost_page').authorize(entry)
    assert authorized.authorized
    assert authorized.key == entry.key
    assert authorized.category is TaskCategory.BROWSE_WAIT


@pytest.mark.parametrize(
    'text',
    [
        'Add to cart and browse for 15s',
        'Place an order and browse for 15s',
        'Buy now and browse for 15s',
        'Share coins and browse for 15s',
        'Redeem now and browse for 15s',
    ],
)
def test_spend_language_outranks_the_duration_heuristic(
    catalogue: TaskCatalogue,
    text: str,
) -> None:
    roster = enumerate_roster(_card((text, 100.0)), catalogue)

    entry = roster.entries[0]
    assert entry.denied
    assert entry.inferred is False
    assert entry.dispatch_target is None
    assert entry.key is None
    if entry.rule is None:
        # A word the catalogue does not spell (redeem) is still captured as an
        # unknown, but it is never turned into a timed visit.
        assert entry.unrecognised
        assert roster.unrecognised_tasks
    else:
        assert entry.rule in {'spending_order', 'spending_cart', 'social'}
        assert roster.unrecognised_tasks == ()


def test_inference_does_not_replace_a_measured_allow_row(catalogue: TaskCatalogue) -> None:
    frame = _snapshot(
        _box('View Super discounts', 80, 100, 700, 140),
        _box('Check out this page for 15 seconds', 80, 150, 700, 190),
        _box('GO', 980, 160, 1040, 190),
    )

    entry = enumerate_roster(frame, catalogue).entries[0]

    assert entry.key == 'super_discounts'
    assert entry.inferred is False
    assert entry.spec is not None
    assert entry.spec.wait_seconds == 15


def test_catalogue_and_discovery_duration_helpers_agree() -> None:
    assert find_task_duration('Browse this page for 15s to earn') == 15
    assert find_task_duration('nothing here') is None
    assert find_task_duration(None, 'wait 1st') is None
    assert infer_timed_visit('Browse for 15s', None) is not None
    assert infer_timed_visit('Browse for 15s', 'Add to cart') is None
    assert infer_timed_decision('Browse for 15s') is not None
    assert infer_timed_decision('') is None
    assert infer_timed_decision('Browse for 15s', card_text='redeem it') is None


def test_timed_helpers_return_none_for_a_known_or_explicitly_denied_entry(catalogue: TaskCatalogue) -> None:
    from dataclasses import replace

    from aliexpress_coins.perception.layout import Row
    from aliexpress_coins.tasks.catalogue import DecisionKind, TaskDecision
    from aliexpress_coins.tasks.discovery import RosterEntry

    allowed = enumerate_roster(_card(('Daily check-in', 100.0)), catalogue).entries[0]
    denied = enumerate_roster(_card(('Add to cart for 15s', 100.0)), catalogue).entries[0]
    unknown = enumerate_roster(_card(('Browse for 15s', 100.0)), catalogue).entries[0]
    raw = replace(
        unknown,
        decision=TaskDecision(
            title=unknown.title,
            subtitle=None,
            decision=DecisionKind.DENY,
            rule=None,
            reason='unrecognised',
        ),
        inferred=False,
        label_fragments=('Browse for', '15s'),
        row=Row((*unknown.row.boxes, _box('stay 15s', 80, 200, 500, 240))),
    )

    assert unknown.inferred
    assert infer_timed_task(allowed) is None
    assert infer_timed_task(denied) is None
    assert isinstance(raw, RosterEntry)
    assert infer_timed_task(raw) is not None


def _unknown_roster(catalogue: TaskCatalogue) -> Roster:
    frame = _card(('View your Coins Savings', 100.0), ('Recap"', 150.0), badge='0/3')
    return enumerate_roster(frame, catalogue, route=None)


def test_infer_timed_task_reads_card_text_without_policy_context(catalogue: TaskCatalogue) -> None:
    from dataclasses import replace

    from aliexpress_coins.perception.layout import Row

    unknown = enumerate_roster(_card(('Mystery card', 100.0)), catalogue).entries[0]
    raw = replace(
        unknown,
        label_fragments=('stay 15s',),
        row=Row((*unknown.row.boxes, _box('stay 15s', 80, 200, 500, 240))),
        policy_context=None,
    )

    decision = infer_timed_task(raw)

    assert decision is not None
    assert decision.inferred
    assert decision.spec is not None
    assert decision.spec.key.startswith(TIMED_VISIT_KEY)


def test_an_unknown_row_saves_its_card_crop_and_one_event(
    tmp_path: Path,
    catalogue: TaskCatalogue,
    caplog: pytest.LogCaptureFixture,
) -> None:
    roster = _unknown_roster(catalogue)
    report = RunReport(tmp_path / 'runs', '20261204T100000Z', budget_seconds=60.0, started_at=CAPTURED_AT)
    artifacts = ArtifactStore(report.runs_dir, report.run_id)
    log = logging.getLogger('test.issue220')

    with caplog.at_level(logging.WARNING, logger='test.issue220'):
        _record_unrecognised_tasks(report, artifacts, roster, log)
        _record_unrecognised_tasks(report, artifacts, roster, log)

    assert len(report.unrecognised_tasks) == 1
    event = report.unrecognised_tasks[0]
    assert event['event'] == 'unrecognised_task'
    assert event['label'] == 'View your Coins Savings Recap'
    assert event['label_fragments'] == ['View your Coins Savings', 'Recap"']
    assert event['action'] == 'GO'
    assert event['badge'] == '0/3'
    assert event['card_geometry'] == [80, 100, 1040, 190]
    assert isinstance(event['crop'], str)
    crop_path = report.run_dir / str(event['crop'])
    assert crop_path.is_file()
    with Image.open(crop_path) as crop:
        assert crop.size == (960, 90)
    assert 'unrecognised-01-view-your-coins-savings-recap' in report.shots
    assert sum('"event":"unrecognised_task"' in record.getMessage() for record in caplog.records) == 1

    report.roster = roster.as_dict()
    report.finish(RunStatus.COMPLETED, budget_used_seconds=1.0, finished_at=CAPTURED_AT)
    report.write()

    summary = report.summary_path.read_text(encoding='utf-8')
    assert '- **Unrecognised tasks:** View your Coins Savings Recap' in summary
    assert '## Unrecognised tasks' in summary
    assert 'View your Coins Savings' in summary
    assert 'Recap"' in summary
    payload = json.loads(report.json_path.read_text(encoding='utf-8'))
    assert payload['unknown_families'] == ['View your Coins Savings Recap']
    assert payload['unrecognised_tasks'][0]['crop'].startswith('shots/unrecognised-01-')
    assert payload['roster']['unrecognised_count'] == 1


def test_a_failed_crop_is_reported_without_losing_the_event(
    tmp_path: Path,
    catalogue: TaskCatalogue,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    roster = _unknown_roster(catalogue)
    report = RunReport(tmp_path / 'runs', '20261204T100001Z', budget_seconds=60.0, started_at=CAPTURED_AT)
    artifacts = ArtifactStore(report.runs_dir, report.run_id)

    def _fail(_snapshot: Snapshot, _name: str) -> object:
        raise OSError('disk full')

    monkeypatch.setattr(artifacts, 'write', _fail)
    _record_unrecognised_tasks(report, artifacts, roster, logging.getLogger('test.issue220.failure'))

    assert report.unrecognised_tasks[0]['crop'] is None
    assert report.artifact_errors
    assert 'disk full' in report.artifact_errors[0]


def test_report_dedupes_the_same_unknown_identity() -> None:
    report = RunReport(
        Path('/tmp/opencode/issue220-runs'), '20261204T100002Z', budget_seconds=1.0, started_at=CAPTURED_AT
    )
    event = {'event': 'unrecognised_task', 'label': 'Daily quiz challenge', 'label_fragments': ['Daily quiz challenge']}

    assert report.record_unrecognised_task(event) is True
    assert report.record_unrecognised_task(dict(event)) is False
    assert report.unrecognised_recorded('daily quiz challenge::daily quiz challenge')
    assert report.unknown_families == ('Daily quiz challenge',)
