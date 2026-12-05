"""Issue #226: bind the restyled sheet's rows across sampled frames.

The 2026-12-04 layout puts a taller card between the title that fits at the
bottom of one frame and the ``GO`` that is only visible on the next sample. The
notifications row also contains the words of the ``Daily check-in`` family in its
own subtitle. These tests replay the two live frames captured after run
``20261204T230043Z`` and prove the three outcomes the run needs:

* an allowed row binds its control instead of being skipped as "no action";
* a title whose control was never read is named with a card crop;
* a visible ``GO`` with no row is a named parse failure, not a no-progress pass.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest
from PIL import Image

from aliexpress_coins.control.popups import load_popup_corpus
from aliexpress_coins.perception.artifacts import ArtifactStore
from aliexpress_coins.perception.geometry import DeviceGeometry
from aliexpress_coins.perception.layout import find_action_in_row, group_rows
from aliexpress_coins.perception.ocr import RapidOcrEngine
from aliexpress_coins.perception.snapshot import Snapshot, TextBox
from aliexpress_coins.runner import engine
from aliexpress_coins.runner.report import RunReport, RunStatus
from aliexpress_coins.tasks.catalogue import TaskCatalogue, load_task_catalogue
from aliexpress_coins.tasks.discovery import (
    DiscoveryRoute,
    Roster,
    RosterObservation,
    UnboundAction,
    UnreadableCard,
    _apply_card_titles,
    _bind_unbound_actions,
    _combine_family_reads,
    _joined_catalogue_title,
    _merge_frame_rosters,
    _merge_unbound_actions,
    _reconcile_unbound_actions,
    _split_known_title_row,
    _unbound_matches_entry,
    enumerate_roster,
    merge_rosters,
)
from aliexpress_coins.tasks.surface import Surface, SurfaceRoute
from tests.test_runner_engine import _Capture, _coin_frame, _context

ROOT = Path(__file__).resolve().parents[1]
FLOWS = ROOT / 'tests' / 'data' / 'flows'
CATALOGUE_PATH = ROOT / 'specs' / 'tasks.yaml'
CAPTURED_AT = datetime(2026, 12, 4, 23, 0, tzinfo=UTC)
SHEET_TOP = FLOWS / 'earn_more_coins_issue_226_sheet_top.png'
SHEET_SCROLLED = FLOWS / 'earn_more_coins_issue_226_sheet_scrolled.png'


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


def _load(path: Path, engine_: RapidOcrEngine) -> Snapshot:
    with Image.open(path) as opened:
        image = opened.convert('RGB')
    return Snapshot(
        image=image,
        boxes=engine_.read(image),
        captured_at=CAPTURED_AT,
        geometry=DeviceGeometry.from_frame(image.width, image.height, density=240, sdk=35),
    )


@pytest.fixture(scope='module')
def ocr() -> RapidOcrEngine:
    return RapidOcrEngine()


@pytest.fixture(scope='module')
def catalogue() -> TaskCatalogue:
    return load_task_catalogue(CATALOGUE_PATH)


@pytest.fixture(scope='module')
def frames(ocr: RapidOcrEngine) -> dict[str, Snapshot]:
    return {
        'top': _load(SHEET_TOP, ocr),
        'scrolled': _load(SHEET_SCROLLED, ocr),
    }


class _Observer:
    """Return one prepared observation; the engine only needs the roster."""

    def __init__(self, roster: Roster) -> None:
        self._roster = roster
        self.sequence = 0

    @property
    def roster(self) -> Roster:
        return self._roster

    def observe(self, *_args: object, **_kwargs: object) -> RosterObservation:
        self.sequence += 1
        return RosterObservation(
            sequence=1,
            timestamp=CAPTURED_AT,
            rows=(),
            surface_variant=Surface.BOOST_PAGE,
            roster=self._roster,
        )


def _surface(roster: Roster) -> Roster:
    return replace(roster, surface_variant=Surface.BOOST_PAGE, routes_taken=(SurfaceRoute.SHORTCUT,))


def _run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    roster: Roster,
    frame: Snapshot,
    catalogue: TaskCatalogue,
) -> Any:
    roster = _surface(roster)
    observer = _Observer(roster)
    monkeypatch.setattr(engine, 'discover_roster', lambda *args, **kwargs: roster)
    monkeypatch.setattr(engine, '_observe', lambda *args, **kwargs: observer.observe())
    context = _context(
        tmp_path,
        capture=_Capture(frame, _coin_frame()),
        catalogue=catalogue,
        corpus=load_popup_corpus(ROOT / 'specs' / 'popups.yaml'),
    )
    context.observer = cast(Any, observer)
    return engine.run_once(context)


def test_the_live_notifications_row_binds_its_control(frames: dict[str, Snapshot], catalogue: TaskCatalogue) -> None:
    roster = enumerate_roster(frames['top'], catalogue, route=DiscoveryRoute.BOOST)
    entry = next(entry for entry in roster.entries if entry.key == 'notifications')

    assert entry.title == 'Enable notifications'
    assert entry.subtitle == 'Never miss your daily check-in!'
    assert entry.action is not None
    assert entry.dispatchable is True
    assert entry.action.text.strip().casefold() in {'go', 'gd', 'od'}
    assert roster.split_failures == ()
    assert roster.unbound_actions == ()


def test_the_live_scrolled_frame_reads_search_and_its_action(
    frames: dict[str, Snapshot],
    catalogue: TaskCatalogue,
) -> None:
    roster = enumerate_roster(frames['scrolled'], catalogue, route=DiscoveryRoute.BOOST)
    entry = next(entry for entry in roster.entries if entry.key == 'search_for_what_you_love')

    assert entry.title == 'Search for what you love'
    assert entry.action is not None
    assert entry.dispatchable is True
    assert roster.card_structure_failures == 0
    assert roster.unbound_actions == ()


def test_a_bottom_edge_title_is_named_with_a_card_crop(
    frames: dict[str, Snapshot],
    catalogue: TaskCatalogue,
) -> None:
    roster = enumerate_roster(frames['top'], catalogue, route=DiscoveryRoute.BOOST)

    assert roster.card_structure_titles == ('Search for what you love',)
    card = next(card for card in roster.unreadable_cards if card.title == 'Search for what you love')
    assert card.key == 'search_for_what_you_love'
    assert card.card_box is not None
    left, top, right, bottom = card.card_box
    assert right > left
    assert bottom > top
    assert card.frame is frames['top']


def test_the_title_frame_and_action_frame_join_by_family(
    frames: dict[str, Snapshot],
    catalogue: TaskCatalogue,
) -> None:
    """The action frame may only carry the subtitle alias ``Earn by using...``."""
    title_only = enumerate_roster(frames['top'], catalogue, route=DiscoveryRoute.BOOST)
    action_frame = _snapshot(
        _box('Earn more coins', 43, 461, 546, 551),
        _box('Earn by using keywords to explore items', 248, 1116, 800, 1166),
        _box('GO', 965, 1227, 1048, 1281),
    )
    action_only = enumerate_roster(action_frame, catalogue, route=DiscoveryRoute.BOOST)
    assert action_only.entries[0].key == 'search_for_what_you_love'
    assert action_only.entries[0].action is not None

    merged = _merge_frame_rosters((title_only, action_only))

    entries = [entry for entry in merged.entries if entry.key == 'search_for_what_you_love']
    assert len(entries) == 1
    search = entries[0]
    assert search.title == 'Search for what you love'
    assert search.action is not None
    assert search.dispatchable is True
    assert merged.card_structure_failures == 0
    assert merged.unbound_actions == ()


def test_a_visible_go_without_a_row_is_a_named_failure_with_a_crop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    catalogue: TaskCatalogue,
) -> None:
    frame = _snapshot(_box('GO', 980, 800, 1040, 860))
    roster = enumerate_roster(frame, catalogue, route=DiscoveryRoute.BOOST)
    assert len(roster.unbound_actions) == 1
    assert roster.unbound_actions[0].action.text == 'GO'

    report = _run(tmp_path, monkeypatch, roster, frame, catalogue)

    assert report.status is RunStatus.FAILED
    assert report.failure_code == 'action_unbound'
    assert report.passes == 1
    assert report.detail is not None
    assert 'consecutive no-progress pass' not in report.detail
    assert 'visible' in report.detail
    assert "'GO'" in report.detail
    assert len(report.unbound_actions) == 1
    crop = report.unbound_actions[0]['crop']
    assert isinstance(crop, str)
    assert (report.run_dir / crop).exists()
    payload = cast(dict[str, Any], json.loads(report.json_path.read_text(encoding='utf-8')))
    assert payload['unbound_actions'][0]['code'] == 'action_unbound'


def test_unbound_evidence_helpers_keep_the_richest_record(
    frames: dict[str, Snapshot],
    catalogue: TaskCatalogue,
) -> None:
    action = UnboundAction(
        action=_box('GO', 980, 800, 1040, 860),
        row='  Enable notifications GO  ',
        title='Enable notifications',
        key='notifications',
        card_box=(980, 800, 1040, 860),
        frame=frames['top'],
    )
    assert action.row == 'Enable notifications GO'
    assert action.card_geometry == (980, 800, 1040, 860)
    assert 'notifications' in action.identity
    assert action.as_dict()['card_geometry'] == [980, 800, 1040, 860]
    assert replace(action, card_box=None).as_dict()['card_geometry'] is None

    richer = replace(action, frame=frames['scrolled'], card_box=None)
    poor = replace(action, frame=None, card_box=None)
    merged = _merge_unbound_actions((poor, richer))
    assert merged == (richer,)

    entry = next(entry for entry in enumerate_roster(frames['top'], catalogue).entries if entry.key == 'notifications')
    actionless = replace(entry, action=None)
    assert _unbound_matches_entry(action, actionless) is True
    assert _unbound_matches_entry(replace(action, key=None, row='Enable notifications GO'), actionless) is True
    assert _unbound_matches_entry(replace(action, key='coins_quiz', row='nothing'), actionless) is False
    assert _unbound_matches_entry(action, replace(actionless, action=entry.action)) is False
    assert _unbound_matches_entry(action, replace(actionless, claimed=True)) is False

    bound, remaining = _bind_unbound_actions((actionless,), (action,))
    assert bound[0].action is action.action
    assert remaining == ()
    unrelated = replace(action, key='coins_quiz', row='Take the coins quiz GO')
    _, remaining = _bind_unbound_actions((actionless,), (unrelated,))
    assert remaining == (unrelated,)


def test_unbound_actions_are_reconciled_when_a_row_or_title_binds(
    frames: dict[str, Snapshot],
    catalogue: TaskCatalogue,
) -> None:
    roster = enumerate_roster(frames['top'], catalogue)
    entry = next(entry for entry in roster.entries if entry.key == 'notifications')
    action = UnboundAction(
        action=_box('GO', 980, 800, 1040, 860),
        row='Enable notifications GO',
        title='Enable notifications',
        key='notifications',
    )

    assert _reconcile_unbound_actions((replace(entry, action=action.action),), (action,)) == ()
    same_title_other_action = replace(entry, action=_box('OD', 980, 800, 1040, 860))
    assert _reconcile_unbound_actions((same_title_other_action,), (action,)) == ()
    assert _reconcile_unbound_actions((), (action,)) == (action,)

    bare = Roster(entries=(), unbound_actions=(action,), unreadable_cards=())
    assert bare.unassigned_action_count == 1

    cards = roster.unreadable_cards
    assert _apply_card_titles((entry,), ()) == (entry,)
    assert _apply_card_titles((entry,), cards)


def test_cross_frame_merge_falls_back_to_ordinary_entry_merge(
    frames: dict[str, Snapshot],
    catalogue: TaskCatalogue,
) -> None:
    roster = enumerate_roster(frames['top'], catalogue)
    entry = next(entry for entry in roster.entries if entry.key == 'notifications')
    later = replace(entry, subtitle='fresher copy')

    combined = _combine_family_reads(entry, later)

    assert combined.subtitle == 'fresher copy'
    assert merge_rosters(roster, replace(roster, entries=(later,))).titles


def test_unbound_parse_detail_ignores_settled_and_exhausted_rows(
    tmp_path: Path,
    frames: dict[str, Snapshot],
    catalogue: TaskCatalogue,
) -> None:
    context = _context(
        tmp_path,
        capture=_Capture(frames['top'], _coin_frame()),
        catalogue=catalogue,
        corpus=load_popup_corpus(ROOT / 'specs' / 'popups.yaml'),
    )
    state = context.state
    roster = enumerate_roster(frames['top'], catalogue)
    notifications = next(entry for entry in roster.entries if entry.key == 'notifications')
    actionless = replace(notifications, action=None)

    def only(entry: Any) -> Roster:
        return replace(
            roster,
            entries=(entry,),
            unbound_actions=(),
            unreadable_cards=(),
            card_structure_failures=0,
            card_structure_titles=(),
            card_structure_keys=(),
        )

    assert engine._unbound_parse_detail(None, state, settled=set(), blocked=set(), blacklisted={}) is None

    unsupported = next(entry for entry in roster.entries if entry.key == 'coins_widget')
    assert engine._unbound_parse_detail(only(unsupported), state, settled=set(), blocked=set(), blacklisted={}) is None
    claimed = replace(actionless, claimed=True)
    assert engine._unbound_parse_detail(only(claimed), state, settled=set(), blocked=set(), blacklisted={}) is None
    assert (
        engine._unbound_parse_detail(only(actionless), state, settled={'notifications'}, blocked=set(), blacklisted={})
        is None
    )
    assert (
        engine._unbound_parse_detail(only(actionless), state, settled=set(), blocked={'notifications'}, blacklisted={})
        is None
    )
    assert (
        engine._unbound_parse_detail(
            only(actionless), state, settled=set(), blocked=set(), blacklisted={'notifications': 2}
        )
        is None
    )
    assert (
        engine._unbound_parse_detail(only(notifications), state, settled=set(), blocked=set(), blacklisted={}) is None
    )
    state.record('notifications')
    assert engine._unbound_parse_detail(only(actionless), state, settled=set(), blocked=set(), blacklisted={}) is None

    card = roster.unreadable_cards[0]
    assert (
        engine._unbound_parse_detail(
            replace(
                roster,
                entries=(),
                unbound_actions=(),
                unreadable_cards=(card,),
                card_structure_titles=(card.title,),
                card_structure_keys=(card.key,),
                card_structure_failures=1,
            ),
            state,
            settled={'search_for_what_you_love'},
            blocked=set(),
            blacklisted={},
        )
        is None
    )


def test_unbound_crop_failures_are_reported_without_ending_the_run(
    tmp_path: Path,
    frames: dict[str, Snapshot],
    catalogue: TaskCatalogue,
) -> None:
    roster = _surface(enumerate_roster(frames['top'], catalogue))
    action = UnboundAction(
        action=_box('GO', 980, 800, 1040, 860),
        row='Enable notifications GO',
        title='Enable notifications',
        key='notifications',
        card_box=(980, 800, 1040, 860),
        frame=frames['top'],
    )
    card = roster.unreadable_cards[0]
    combined = replace(roster, entries=(), unbound_actions=(action,), unreadable_cards=(card,))

    class _BrokenArtifacts:
        def write(self, *_args: object, **_kwargs: object) -> None:
            raise OSError('disk full')

    report = RunReport(tmp_path, 'unbound-crops', budget_seconds=60.0, started_at=CAPTURED_AT)
    engine._record_unbound_evidence(report, cast(Any, _BrokenArtifacts()), combined, engine.LOG)

    assert len(report.unbound_actions) == 1
    assert len(report.unreadable_cards) == 1
    assert len(report.artifact_errors) == 2

    engine._record_unbound_evidence(report, cast(Any, _BrokenArtifacts()), combined, engine.LOG)
    assert len(report.unbound_actions) == 1
    assert len(report.unreadable_cards) == 1

    bare_action = replace(action, frame=None, card_box=None)
    bare_report = RunReport(tmp_path, 'unbound-bare', budget_seconds=60.0, started_at=CAPTURED_AT)
    engine._record_unbound_evidence(
        bare_report,
        cast(Any, _BrokenArtifacts()),
        replace(combined, unbound_actions=(bare_action,), unreadable_cards=()),
        engine.LOG,
    )
    assert bare_report.unbound_actions[0]['crop'] is None

    bare_card = replace(card, frame=None, card_box=None)
    card_report = RunReport(tmp_path, 'unreadable-bare', budget_seconds=60.0, started_at=CAPTURED_AT)
    engine._record_unbound_evidence(
        card_report,
        cast(Any, _BrokenArtifacts()),
        replace(combined, unbound_actions=(), unreadable_cards=(bare_card,)),
        engine.LOG,
    )
    assert card_report.unreadable_cards[0]['crop'] is None


def test_a_known_title_at_the_card_edge_has_no_split_owner(
    catalogue: TaskCatalogue,
) -> None:
    frame = _snapshot(
        _box('Browse surprise items', 100, 1000, 500, 1040),
        _box('Turn on notifications', 550, 1000, 900, 1040),
        _box('GO', 980, 1010, 1040, 1050),
    )
    row = group_rows(frame.boxes, frame.geometry)[0]
    action = find_action_in_row(row)
    assert action is not None

    parts, failure = _split_known_title_row(row, action, ('GO',))

    assert parts == (row,)
    assert failure is None
    assert catalogue.allowed_keys


def test_unrun_skips_an_attempted_row_and_an_empty_catalogue_is_not_a_contradiction(
    tmp_path: Path,
    frames: dict[str, Snapshot],
    catalogue: TaskCatalogue,
) -> None:
    context = _context(
        tmp_path,
        capture=_Capture(frames['top'], _coin_frame()),
        catalogue=catalogue,
        corpus=load_popup_corpus(ROOT / 'specs' / 'popups.yaml'),
        first_run=True,
    )
    roster = _surface(enumerate_roster(frames['top'], catalogue))
    entry = next(entry for entry in roster.entries if entry.key == 'notifications')
    report = RunReport(tmp_path, 'unrun', budget_seconds=60.0, started_at=CAPTURED_AT)

    engine._record_unrun(
        report,
        replace(roster, entries=(entry,)),
        context.state,
        {engine._identity(entry)},
        status=RunStatus.COMPLETED,
        detail=None,
        logger=engine.LOG,
    )

    assert report.skipped == []
    empty_catalogue = replace(catalogue, allowed=(), denied=())
    assert engine._empty_day_contradiction(replace(roster, entries=(entry,)), context.state, empty_catalogue) is False


def test_an_unreadable_card_is_a_named_failure_with_a_crop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    frames: dict[str, Snapshot],
    catalogue: TaskCatalogue,
) -> None:
    full = enumerate_roster(frames['top'], catalogue, route=DiscoveryRoute.BOOST)
    search_only = replace(full, entries=())
    assert search_only.card_structure_titles == ('Search for what you love',)

    report = _run(tmp_path, monkeypatch, search_only, frames['top'], catalogue)

    assert report.status is RunStatus.FAILED
    assert report.failure_code == 'action_unbound'
    assert report.passes == 1
    assert report.detail is not None
    assert "'Search for what you love' had no readable card structure" in report.detail
    assert len(report.unreadable_cards) == 1
    crop = report.unreadable_cards[0]['crop']
    assert isinstance(crop, str)
    assert (report.run_dir / crop).exists()


def test_a_blank_joined_title_is_not_a_catalogue_family(catalogue: TaskCatalogue) -> None:
    candidates = (_box('', 100, 1000, 500, 1040), _box(' ', 550, 1000, 900, 1040))

    assert _joined_catalogue_title(candidates, catalogue) is None


def test_unbound_evidence_without_a_crop_still_records_the_event(
    tmp_path: Path,
    frames: dict[str, Snapshot],
) -> None:
    action = UnboundAction(
        action=_box('GO', 980, 800, 1040, 860),
        row='Enable notifications GO',
        title='Enable notifications',
        key='notifications',
        card_box=None,
        frame=frames['top'],
    )
    card = UnreadableCard(
        title='Search for what you love',
        key='search_for_what_you_love',
        card_box=None,
        frame=frames['top'],
    )
    roster = Roster(
        entries=(),
        unbound_actions=(action,),
        unreadable_cards=(card,),
        card_structure_failures=1,
        card_structure_titles=(card.title,),
        card_structure_keys=(card.key,),
    )
    report = RunReport(tmp_path, 'unbound-no-geometry', budget_seconds=60.0, started_at=CAPTURED_AT)

    engine._record_unbound_evidence(report, ArtifactStore(tmp_path, 'unbound-no-geometry'), roster, engine.LOG)

    assert report.unbound_actions[0]['crop'] is None
    assert report.unreadable_cards[0]['crop'] is None


def test_a_run_selects_the_live_notification_row_and_records_its_credit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    frames: dict[str, Snapshot],
    catalogue: TaskCatalogue,
) -> None:
    merged = _surface(
        _merge_frame_rosters(
            (
                enumerate_roster(frames['top'], catalogue, route=DiscoveryRoute.BOOST),
                enumerate_roster(frames['scrolled'], catalogue, route=DiscoveryRoute.BOOST),
            ),
        ),
    )
    observer = _Observer(merged)
    monkeypatch.setattr(engine, 'discover_roster', lambda *args, **kwargs: merged)
    monkeypatch.setattr(engine, '_observe', lambda *args, **kwargs: observer.observe())
    context = _context(
        tmp_path,
        capture=_Capture(frames['top'], _coin_frame()),
        catalogue=catalogue,
        corpus=load_popup_corpus(ROOT / 'specs' / 'popups.yaml'),
    )
    context.observer = cast(Any, observer)
    for spec in catalogue.allowed:
        if spec.key == 'notifications':
            continue
        for _ in range(spec.max_per_run):
            context.state.record(spec.key)
    for entry in merged.allowed_entries:
        if entry.key is not None and entry.key != 'notifications' and context.state.count(entry.key) == 0:
            context.state.record(entry.key)

    def dispatch(_context: Any, _controller: Any, entry: Any) -> Any:
        assert entry.key == 'notifications'
        _context.state.record(entry.key)
        return engine.EngineResult('completed', 'fake', 'notification credit recorded', True, {'key': entry.key})

    monkeypatch.setattr(engine, '_dispatch_entry', dispatch)

    report = engine.run_once(context)

    assert [task.key for task in report.tasks] == ['notifications']
    assert report.tasks[0].completed is True
    assert context.state.count('notifications') == 1


@pytest.mark.parametrize(
    'copy',
    [
        'Tap 3 items on this page Turn  on notifications',
        'Tap 3 items on this page, Turn on notifications!',
    ],
)
def test_embedded_title_variants_still_withhold_the_shared_control(
    copy: str,
    catalogue: TaskCatalogue,
) -> None:
    frame = _snapshot(
        _box('Earn more coins', 100, 10, 500, 40),
        _box('Browse surprise items', 80, 1100, 700, 1140),
        _box(copy, 80, 1150, 700, 1190),
        _box('GD', 980, 1181, 1040, 1211),
    )

    roster = enumerate_roster(frame, catalogue, route=DiscoveryRoute.BOOST)

    assert roster.entries[0].title == 'Browse surprise items'
    assert roster.entries[0].action is None
    assert roster.entries[0].dispatchable is False
    assert roster.split_failures[0].title == 'Turn on notifications'
    assert roster.split_failures[0].recovered is False


@pytest.mark.parametrize('title', ['Place an order on this page', 'Water to win a US $0.10 prize'])
def test_a_refused_unreadable_card_is_not_a_fatal_parse_failure(
    title: str,
    tmp_path: Path,
    catalogue: TaskCatalogue,
) -> None:
    frame = _snapshot(_box(title, 80, 1100, 700, 1140))
    roster = enumerate_roster(frame, catalogue, route=DiscoveryRoute.BOOST)
    context = _context(
        tmp_path,
        capture=_Capture(frame, _coin_frame()),
        catalogue=catalogue,
        corpus=load_popup_corpus(ROOT / 'specs' / 'popups.yaml'),
    )

    card = roster.unreadable_cards[0]
    assert card.key in {'spending_order', 'currency_water'}
    assert card.allowed is False
    assert engine._unbound_parse_detail(roster, context.state, settled=set(), blocked=set(), blacklisted={}) is None
