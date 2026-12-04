"""Focused edge coverage for the issue #220 paths.

These are not another acceptance story: the live-frame file owns that. They
exercise the negative branches the guard and the crop helper rely on, so a small
change cannot turn an unknown card into a dispatch or lose its evidence.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from PIL import Image

from aliexpress_coins.perception.artifacts import ArtifactStore
from aliexpress_coins.perception.geometry import DeviceGeometry
from aliexpress_coins.perception.layout import Row
from aliexpress_coins.perception.snapshot import Snapshot, TextBox
from aliexpress_coins.runner import engine
from aliexpress_coins.runner.report import RunReport
from aliexpress_coins.runner.state import DailyStateStore
from aliexpress_coins.tasks import discovery as discovery_module
from aliexpress_coins.tasks.catalogue import (
    TIMED_VISIT_KEY,
    AllowedTaskSpec,
    ContaminatedMatch,
    DecisionKind,
    TaskCatalogue,
    TaskCategory,
    TaskDecision,
    TaskPolicyContext,
    _merge_contamination,
    infer_timed_visit,
    load_task_catalogue,
)
from aliexpress_coins.tasks.discovery import (
    DiscoveryRoute,
    UnrecognisedTask,
    _card_lines,
    _card_rect,
    _fragment_index,
    _horizontal_overlap,
    _joined_known_title,
    _looks_like_fragment,
    _resolve_card_title,
    _strip_dangling_quote,
    enumerate_roster,
    infer_timed_task,
)
from aliexpress_coins.tasks.dispatch import DispatchGate

ROOT = Path(__file__).resolve().parents[1]
CATALOGUE_PATH = ROOT / 'specs' / 'tasks.yaml'
CAPTURED_AT = datetime(2026, 12, 4, 11, 52, tzinfo=UTC)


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


def _card(*lines: tuple[str, float], action: str = 'GO') -> Snapshot:
    boxes = [_box(text, 80, top, 700, top + 40) for text, top in lines]
    boxes.append(_box(action, 980, lines[-1][1] + 10, 1040, lines[-1][1] + 40))
    return _snapshot(*boxes)


@pytest.fixture(scope='module')
def catalogue() -> TaskCatalogue:
    return load_task_catalogue(CATALOGUE_PATH)


def test_unknown_task_properties_and_event_shape() -> None:
    task = UnrecognisedTask(
        'Daily quiz challenge',
        label_fragments=('Daily', 'quiz challenge'),
        subtitle='Unlock coins rewards as you play',
        action='OD',
        badge='0/2',
        card_geometry=(1, 2, 3, 4),
        surface='boost_page',
        crop='shots/unrecognised-01-daily-quiz-challenge.png',
    )

    assert task.label == 'Daily quiz challenge'
    assert task.identity == 'daily quiz challenge::daily | quiz challenge'
    event = task.as_dict()
    assert event['event'] == 'unrecognised_task'
    assert event['card_box'] == [1, 2, 3, 4]
    assert event['action_glyph'] == 'OD'


def test_fragment_and_quote_helpers_reject_whole_labels_and_empty_text() -> None:
    assert _looks_like_fragment('') is False
    assert _looks_like_fragment('Take the coins quiz') is False
    assert _looks_like_fragment('Daily quiz challenge') is False
    assert _looks_like_fragment('for you!') is True
    assert _looks_like_fragment('Recap"') is True

    assert _strip_dangling_quote(None) == ''
    assert _strip_dangling_quote('Recap"') == 'Recap'
    assert _strip_dangling_quote('"balanced"') == '"balanced"'

    assert _fragment_index((_box('Invent a new task', 80, 100, 700, 140),)) is None
    assert _fragment_index((_box('Recap"', 80, 100, 300, 140),)) == 0
    assert _joined_known_title(()) is None


def test_card_geometry_helpers_clamp_and_reject_empty_rectangles() -> None:
    frame = _snapshot()
    assert _card_rect((), frame) is None
    assert _card_rect((_box('zero', 100, 100, 100, 100),), frame) is None
    assert _card_rect((_box('card', -10, -10, 1300, 2100),), frame) == (0, 0, 1200, 2000)

    left = Row((_box('left', 100, 100, 300, 140),))
    assert _horizontal_overlap(left, _box('right', 200, 100, 400, 140)) is True
    assert _horizontal_overlap(left, _box('right', 900, 100, 1100, 140)) is False


def test_card_title_resolution_joins_a_known_wrapped_title(catalogue: TaskCatalogue) -> None:
    first = _box('Explore sponsored', 80, 100, 700, 140)
    second = _box('items', 80, 150, 300, 190)
    resolved = _resolve_card_title((second,), (first, second), 1, catalogue, (first, second))

    assert resolved.title == 'Explore sponsored items'
    assert resolved.reconstructed is True
    assert resolved.subtitle is None


def test_card_title_resolution_keeps_an_unknown_tail_whole(catalogue: TaskCatalogue) -> None:
    first = _box('View your Coins Savings', 80, 100, 700, 140)
    tail = _box('Recap"', 80, 150, 300, 190)
    resolved = _resolve_card_title((first, tail), (first, tail), 0, catalogue, (first, tail))

    assert resolved.title == 'View your Coins Savings Recap'
    assert resolved.reconstructed is True
    assert resolved.title_boxes == (first, tail)


def test_card_title_resolution_handles_no_candidates(catalogue: TaskCatalogue) -> None:
    resolved = _resolve_card_title((), (), 0, catalogue, ())

    assert resolved.title is None
    assert resolved.subtitle is None
    assert resolved.reconstructed is False


def test_card_lines_stop_on_a_gap_a_missing_horizon_and_a_titleless_prior() -> None:
    action = _box('GO', 980, 510, 1040, 540)
    current = Row((_box('Tail"', 100, 500, 300, 540), action))
    cluster_of = {id(box): 0 for box in (*current.boxes,)}
    far = Row((_box('Title', 100, 100, 700, 140),))
    cluster_of.update({id(box): 0 for box in far.boxes})
    offset = Row((_box('Title', 900, 450, 1100, 490),))
    cluster_of.update({id(box): 0 for box in offset.boxes})
    badge_only = Row((_box('0/3', 100, 450, 200, 490),))
    cluster_of.update({id(box): 0 for box in badge_only.boxes})

    assert (
        _card_lines(current, action, ('GO',), rows=(far, current), index=1, cluster_of=cluster_of, tolerance=50)[2] == 0
    )
    assert (
        _card_lines(current, action, ('GO',), rows=(offset, current), index=1, cluster_of=cluster_of, tolerance=200)[2]
        == 0
    )
    assert (
        _card_lines(
            current, action, ('GO',), rows=(badge_only, current), index=1, cluster_of=cluster_of, tolerance=200
        )[2]
        == 0
    )


def test_contamination_is_not_reported_twice() -> None:
    match = ContaminatedMatch(pattern='cart', field='subtitle', source='neighbour')

    assert _merge_contamination([match], (match,)) == [match]


def test_timed_visit_helper_rejects_zero_and_an_empty_label() -> None:
    assert infer_timed_visit('Wait 0s', None) is None
    assert infer_timed_visit('', 'wait 15s') is None
    title = infer_timed_visit('Wait 15s', None)
    subtitle = infer_timed_visit('Wait', 'for 15s')
    assert title is not None
    assert title[2] == 'title'
    assert subtitle is not None
    assert subtitle[2] == 'subtitle'


def test_inferred_decision_renders_its_inferred_flag() -> None:
    timed = TaskDecision(
        title='Wait 15s',
        subtitle=None,
        decision=DecisionKind.ALLOW,
        rule=TIMED_VISIT_KEY,
        reason=None,
        spec=AllowedTaskSpec(
            key=TIMED_VISIT_KEY,
            label_patterns=('Wait 15s',),
            category=TaskCategory.BROWSE_WAIT,
            wait_seconds=20,
        ),
        inferred=True,
    )
    assert timed.as_dict()['inferred'] is True


def test_infer_timed_task_requires_attested_title_and_subtitle(catalogue: TaskCatalogue) -> None:
    unknown = enumerate_roster(_card(('Mystery card', 100.0)), catalogue).entries[0]
    raw = replace(
        unknown,
        label_fragments=('Mystery card', 'stay 15s'),
        row=Row((*unknown.row.boxes, _box('stay 15s', 80, 200, 500, 240))),
        policy_context=TaskPolicyContext(title_elements=('Mystery card',), subtitle_elements=()),
    )

    wrong_title = replace(raw, policy_context=TaskPolicyContext(title_elements=('other',)))
    assert infer_timed_task(wrong_title) is None
    assert infer_timed_task(replace(raw, policy_context=TaskPolicyContext(title_elements=()))) is None
    assert infer_timed_task(replace(raw, policy_context=None)) is not None

    with_subtitle = replace(raw, subtitle='mystery subtitle')
    wrong_subtitle = replace(
        with_subtitle,
        policy_context=TaskPolicyContext(title_elements=('Mystery card',), subtitle_elements=('other',)),
    )
    assert infer_timed_task(wrong_subtitle) is not None
    assert infer_timed_task(raw) is not None


def test_dispatch_gate_uses_the_card_text_for_the_inferred_fallback(catalogue: TaskCatalogue) -> None:
    unknown = enumerate_roster(_card(('Mystery card', 100.0)), catalogue).entries[0]
    raw = replace(
        unknown,
        label_fragments=('Mystery card', 'stay 15s'),
        row=Row((*unknown.row.boxes, _box('stay 15s', 80, 200, 500, 240))),
        policy_context=TaskPolicyContext(title_elements=('Mystery card',), subtitle_elements=()),
    )

    authorized = DispatchGate(catalogue, surface='boost_page').authorize(raw)

    assert authorized.key is not None
    assert authorized.key.startswith(TIMED_VISIT_KEY)
    assert authorized.category is TaskCategory.BROWSE_WAIT


def test_dispatch_gate_accepts_a_row_discovery_already_inferred_from_card_text(
    catalogue: TaskCatalogue,
) -> None:
    unknown = enumerate_roster(_card(('Mystery card', 100.0)), catalogue).entries[0]
    key = f'{TIMED_VISIT_KEY}_mystery_card'
    spec = AllowedTaskSpec(
        key=key,
        label_patterns=('Mystery card',),
        category=TaskCategory.BROWSE_WAIT,
        wait_seconds=20,
    )
    inferred = TaskDecision(
        title='Mystery card',
        subtitle=None,
        decision=DecisionKind.ALLOW,
        rule=key,
        reason=None,
        spec=spec,
        inferred=True,
    )
    raw = replace(
        unknown,
        decision=inferred,
        inferred=True,
        label_fragments=('Mystery card', 'stay 15s'),
        row=Row((*unknown.row.boxes, _box('stay 15s', 80, 200, 500, 240))),
        policy_context=TaskPolicyContext(title_elements=('Mystery card',), subtitle_elements=()),
    )
    assert raw.unrecognised is False

    authorized = DispatchGate(catalogue, surface='boost_page').authorize(raw)

    assert authorized.key == key
    assert authorized.inferred is True


def test_a_catalogue_matching_subtitle_is_not_absorbed_into_an_unknown_title(
    catalogue: TaskCatalogue,
) -> None:
    entry = enumerate_roster(_card(('Mystery card', 100.0), ('Add to cart', 150.0)), catalogue).entries[0]

    assert entry.title == 'Mystery card'
    assert entry.subtitle == 'Add to cart'
    assert entry.denied
    assert entry.rule == 'spending_cart'
    assert entry.reconstructed is False


def test_a_capitalised_known_title_continuation_still_rejoins(catalogue: TaskCatalogue) -> None:
    entry = enumerate_roster(
        _card(('Learn to save', 100.0), ('Money with Coins Credits', 150.0)),
        catalogue,
    ).entries[0]

    assert entry.title == 'Learn to save money with Coins Credits'
    assert entry.key == 'learn_to_save'
    assert entry.subtitle is None
    assert entry.reconstructed is True


def test_a_non_ascii_timed_label_gets_a_valid_ascii_key() -> None:
    inferred = infer_timed_visit('Café 15s', None)

    assert inferred is not None
    assert inferred[0].key == 'timed_visit_cafe_15s'
    assert inferred[0].key.isascii()


@pytest.mark.parametrize(
    ('lines', 'key', 'title'),
    [
        (
            (('Each correct', 100.0), ('Answer grants you', 150.0)),
            'coins_quiz',
            'Each correct Answer grants you',
        ),
        (
            (('Browse, shop', 100.0), ('And save', 150.0)),
            'sponsored_items',
            'Browse, shop And save',
        ),
    ],
)
def test_capitalised_catalogue_alias_continuations_rejoin(
    catalogue: TaskCatalogue,
    lines: tuple[tuple[str, float], ...],
    key: str,
    title: str,
) -> None:
    entry = enumerate_roster(_card(*lines), catalogue).entries[0]

    assert entry.title == title
    assert entry.key == key
    assert entry.subtitle is None
    assert entry.reconstructed is True


def test_a_failed_inferred_timed_row_remains_claimable_work(
    tmp_path: Path,
    catalogue: TaskCatalogue,
) -> None:
    report = RunReport(tmp_path / 'runs', 'run-220-claimable', budget_seconds=10.0, started_at=CAPTURED_AT)
    report.record_task(
        title='Mystery timed card',
        key=f'{TIMED_VISIT_KEY}_mystery_timed_card',
        category=TaskCategory.BROWSE_WAIT.value,
        outcome='failed',
        verification='no_change',
        detail='unverified',
        duration_seconds=1.0,
        completed=False,
        result={},
    )
    state = DailyStateStore(tmp_path / 'state', clock=lambda: CAPTURED_AT)

    failures = engine._claimable_task_failures(report, state, catalogue)

    assert [task.key for task in failures] == [f'{TIMED_VISIT_KEY}_mystery_timed_card']


def test_enumeration_uses_the_inferred_fallback_for_duration_outside_the_title(
    monkeypatch: pytest.MonkeyPatch,
    catalogue: TaskCatalogue,
) -> None:
    frame = _card(('Mystery card', 100.0))
    spec = AllowedTaskSpec(
        key=TIMED_VISIT_KEY,
        label_patterns=('Mystery card',),
        category=TaskCategory.BROWSE_WAIT,
        wait_seconds=20,
    )
    decision = TaskDecision(
        title='Mystery card',
        subtitle=None,
        decision=DecisionKind.ALLOW,
        rule=TIMED_VISIT_KEY,
        reason=None,
        spec=spec,
        inferred=True,
    )
    monkeypatch.setattr(discovery_module, 'infer_timed_decision', lambda *_args, **_kwargs: decision)

    entry = enumerate_roster(frame, catalogue).entries[0]

    assert entry.inferred is True
    assert entry.key == TIMED_VISIT_KEY


def test_unknown_entry_exposes_card_geometry_and_its_frame(catalogue: TaskCatalogue) -> None:
    entry = enumerate_roster(_card(('Mystery card', 100.0)), catalogue).entries[0]
    assert entry.unrecognised_task() is not None
    assert entry.card_geometry == entry.card_box
    assert entry.snapshot is entry.frame

    allowed = enumerate_roster(_card(('Daily check-in', 100.0)), catalogue).entries[0]
    assert allowed.unrecognised_task() is None


def test_unknown_capture_without_a_frame_still_records_the_event(
    tmp_path: Path,
    catalogue: TaskCatalogue,
) -> None:
    roster = enumerate_roster(_card(('Mystery card', 100.0)), catalogue, route=DiscoveryRoute.BOOST)
    report = RunReport(tmp_path, 'run-220-no-frame', budget_seconds=10.0, started_at=CAPTURED_AT)
    artifacts = ArtifactStore(tmp_path, 'run-220-no-frame')
    entry = replace(roster.entries[0], frame=None, card_box=None)
    roster = replace(roster, entries=(entry,))

    engine._record_unrecognised_tasks(report, artifacts, roster, logging.getLogger('test.issue220.noframe'))

    assert report.unrecognised_tasks[0]['crop'] is None
    assert report.unrecognised_tasks[0]['label'] == 'Mystery card'


def test_unknown_capture_respects_a_record_race(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    catalogue: TaskCatalogue,
) -> None:
    roster = enumerate_roster(_card(('Mystery card', 100.0)), catalogue, route=DiscoveryRoute.BOOST)
    report = RunReport(tmp_path, 'run-220-race', budget_seconds=10.0, started_at=CAPTURED_AT)
    artifacts = ArtifactStore(tmp_path, 'run-220-race')

    monkeypatch.setattr(report, 'record_unrecognised_task', lambda *_args, **_kwargs: False)
    engine._record_unrecognised_tasks(report, artifacts, roster, logging.getLogger('test.issue220.race'))

    assert report.unrecognised_tasks == []
