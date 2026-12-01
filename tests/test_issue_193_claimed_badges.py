"""Issue #193: a claimed badge on the sheet outranks the collector's count.

The run recorded on 2026-11-30 finished with every visible row claimed but kept
the night open because the day state counted only the dispatches the collector
itself had made. Claims made out of band (the live verification sessions in
#183/#189) never reached the store, so ``sponsored_items`` was stored as 6/6
worth of nothing: count ``2`` while the device showed ``6/6`` and the row was
already claimed.

These tests replay the claimed shape of the live 2026-11-30 sheet (the two #189
frames with their ``GO`` controls removed) and the recorded claimed sheet from
#171. They never reach a device. The rule is one-directional: a claimed badge
raises the stored count, a higher stored count is never lowered, and a family
that is genuinely absent from a complete sheet still keeps the night open.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest
from PIL import Image

from aliexpress_coins.control.popups import PopupCorpus, load_popup_corpus
from aliexpress_coins.perception.geometry import DeviceGeometry
from aliexpress_coins.perception.layout import parse_progress_badge
from aliexpress_coins.perception.ocr import RapidOcrEngine
from aliexpress_coins.perception.snapshot import Snapshot, TextBox
from aliexpress_coins.runner import engine
from aliexpress_coins.runner.engine import RunContext
from aliexpress_coins.runner.errors import StateError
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
    _Capture,
    _coin_frame,
    _context,
    _surface,
)

ROOT = Path(__file__).resolve().parents[1]
FLOWS = ROOT / 'tests' / 'data' / 'flows'
CATALOGUE: TaskCatalogue = load_task_catalogue(ROOT / 'specs' / 'tasks.yaml')
CORPUS_PATH = ROOT / 'specs' / 'popups.yaml'
CAPTURED_AT = datetime(2026, 11, 30, 23, 11, tzinfo=UTC)
TOP = FLOWS / 'earn_more_coins_issue_189_sheet_top.png'
BOTTOM = FLOWS / 'earn_more_coins_issue_189_sheet_bottom.png'
RECORDED_CLAIMED = FLOWS / 'recently_viewed_issue_171_claimed.png'

_ACTION_READINGS = frozenset({'go', 'g0', 'gd', 'od'})
"""The measured variants of a live control; none is a claimed card."""

_CLAIMED_KEYS = ('recently_viewed', 'search_for_what_you_love', 'shopping_credits_checkin')
"""The three families the live sessions claimed out of band on 2026-11-30."""


@pytest.fixture(scope='module')
def engine_ocr() -> RapidOcrEngine:
    return RapidOcrEngine()


@pytest.fixture(scope='module')
def corpus() -> PopupCorpus:
    return load_popup_corpus(CORPUS_PATH)


def _load(path: Path, ocr: RapidOcrEngine) -> Snapshot:
    with Image.open(path) as opened:
        image = opened.convert('RGB')
    return Snapshot(
        image=image,
        boxes=ocr.read(image),
        captured_at=CAPTURED_AT,
        geometry=DeviceGeometry.from_frame(image.width, image.height, density=240, sdk=35),
    )


def _claimed_variant(frame: Snapshot, *, max_y: float) -> Snapshot:
    """Today's frame with its live controls removed, as an already-claimed card.

    A claimed card keeps its title, badge, subtitle and reward and loses only the
    ``GO`` control. Its counter is finished too: an incomplete ``0/6`` beside no
    control is contrary evidence, not a claim (#195). The bottom partial row
    below ``max_y`` is cut from the top viewport so the claimed sheet is a clean
    complete read, exactly as the live sheet's first screenful stops above the
    next card.
    """

    def completed(box: TextBox) -> TextBox:
        badge = parse_progress_badge(box.text)
        if badge is None:
            return box
        _done, total = badge
        return replace(box, text=f'{total}/{total}')

    boxes = tuple(
        completed(box)
        for box in frame.boxes
        if box.text.strip().casefold() not in _ACTION_READINGS and box.bbox[1] < max_y
    )
    return replace(frame, boxes=boxes)


def _as_boost_roster(frame: Snapshot) -> Roster:
    first = replace(
        enumerate_roster(frame, CATALOGUE, route=DiscoveryRoute.BOOST),
        surface_variant=Surface.BOOST_PAGE,
        routes_taken=(SurfaceRoute.SHORTCUT,),
        scroll_count=1,
        scroll_attempts=1,
    )
    # The real claimed pill has no OCR text. Two settled reads of the same
    # frame are the positive evidence a single mid-render read lacks (#195).
    second = enumerate_roster(frame, CATALOGUE, route=DiscoveryRoute.BOOST)
    return replace(merge_rosters(first, second), surface_variant=Surface.BOOST_PAGE, scroll_count=1, scroll_attempts=1)


def _today_claimed_sheet(ocr: RapidOcrEngine) -> tuple[Roster, Snapshot]:
    """The live 2026-11-30 sheet as the out-of-band claims left it."""
    top = _claimed_variant(_load(TOP, ocr), max_y=1800)
    bottom = _claimed_variant(_load(BOTTOM, ocr), max_y=1900)
    return merge_rosters(_as_boost_roster(top), _as_boost_roster(bottom)), top


def _rotation(report: Any) -> dict[str, Any]:
    return cast(dict[str, Any], cast(dict[str, Any], report.roster)['rotation'])


def _context_for(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    roster: Roster,
    frame: Snapshot,
    corpus: PopupCorpus,
) -> RunContext:
    _surface(monkeypatch, roster, frame)
    context = _context(
        tmp_path,
        capture=_Capture(frame, _coin_frame()),
        catalogue=CATALOGUE,
        corpus=corpus,
        max_tasks=12,
    )
    scripted = _ScriptedObserver(roster, [_observation(index, roster) for index in range(1, 12)])
    monkeypatch.setattr(engine, '_observe', lambda *args, **kwargs: scripted.observe())
    context.observer = cast(Any, scripted)
    return context


def _seed_other_families(context: RunContext, roster: Roster, *, keep: set[str]) -> None:
    """Mark every family not under test as already earned today."""
    present = {entry.key for entry in roster.allowed_entries if entry.key is not None}
    for spec in CATALOGUE.allowed:
        if spec.key in present or spec.key in keep:
            continue
        for _ in range(spec.max_per_run):
            context.state.record(spec.key)


def _logger() -> logging.Logger:
    logger = logging.getLogger('test.issue_193')
    logger.setLevel(logging.INFO)
    return logger


def test_reconcile_completion_only_raises_the_stored_count(tmp_path: Path) -> None:
    state = DailyStateStore(tmp_path, clock=lambda: CAPTURED_AT)

    state.blacklist_task('sponsored_items', 2)
    assert state.reconcile_completion('sponsored_items', 6) == 6
    assert state.count('sponsored_items') == 6
    # Device evidence also clears the collector's own failed-attempt streak.
    assert state.blacklist_attempts('sponsored_items') is None
    # A lower device reading never lowers a higher stored count.
    assert state.reconcile_completion('sponsored_items', 2) == 6
    assert state.count('sponsored_items') == 6

    with pytest.raises(StateError, match='non-negative integer'):
        state.reconcile_completion('sponsored_items', -1)


def test_the_recorded_claimed_sheet_reconciles_sponsored_items_from_2_to_6(
    engine_ocr: RapidOcrEngine,
    tmp_path: Path,
) -> None:
    """The #171 frame's claimed cards carry the 6/6 badge the state had lost."""
    roster = _as_boost_roster(_load(RECORDED_CLAIMED, engine_ocr))
    state = DailyStateStore(tmp_path, clock=lambda: CAPTURED_AT)
    state.record('sponsored_items')
    state.record('sponsored_items')
    assert state.count('sponsored_items') == 2

    reconciled = engine._reconcile_claimed_families(roster, state, CATALOGUE, _logger())

    assert set(reconciled) == {'recently_viewed', 'sponsored_items', 'surprise_items'}
    assert state.count('sponsored_items') == 6
    assert state.count('surprise_items') == 2
    assert state.count('recently_viewed') == 1
    # The correction is idempotent: a second read reports nothing new.
    assert engine._reconcile_claimed_families(roster, state, CATALOGUE, _logger()) == ()
    assert state.count('sponsored_items') == 6


def test_a_sheet_claimed_family_that_the_state_undercounts_closes_the_night(
    engine_ocr: RapidOcrEngine,
    corpus: PopupCorpus,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    roster, frame = _today_claimed_sheet(engine_ocr)
    context = _context_for(tmp_path, monkeypatch, roster, frame, corpus)
    _seed_other_families(context, roster, keep=set(_CLAIMED_KEYS))
    assert context.state.count('search_for_what_you_love') == 0

    report = engine.run_once(context)

    snapshot = context.state.snapshot()
    assert snapshot.completions['search_for_what_you_love'] == 2
    assert snapshot.completions['recently_viewed'] == 1
    assert snapshot.completions['shopping_credits_checkin'] == 1
    rotation = _rotation(report)
    assert rotation['reconciled_families'] == sorted(_CLAIMED_KEYS)
    assert rotation['unread_families'] == []
    assert rotation['confirmed'] is True
    assert report.night is not None
    assert report.night['outcome'] == 'exhausted'
    assert snapshot.completed_night is True
    line = next(
        line
        for line in report.summary_path.read_text(encoding='utf-8').splitlines()
        if line.startswith('- **Rotation:**')
    )
    assert "reconciled 3 families from the sheet's claimed badges" in line
    assert 'recently_viewed' in line
    assert 'search_for_what_you_love' in line
    assert 'shopping_credits_checkin' in line
    assert 'claimable but unseen' not in line


def test_a_claimable_family_absent_from_a_complete_sheet_keeps_the_night_open(
    engine_ocr: RapidOcrEngine,
    corpus: PopupCorpus,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Absence is not a claimed badge: #181/#159 still own that answer."""
    roster, frame = _today_claimed_sheet(engine_ocr)
    context = _context_for(tmp_path, monkeypatch, roster, frame, corpus)
    _seed_other_families(context, roster, keep={*_CLAIMED_KEYS, 'notifications'})

    report = engine.run_once(context)

    rotation = _rotation(report)
    assert rotation['reconciled_families'] == sorted(_CLAIMED_KEYS)
    assert rotation['unread_families'] == ['notifications']
    assert report.night is not None
    assert report.night['outcome'] == 'incomplete_roster'
    assert context.state.snapshot().completed_night is False
    line = next(
        line
        for line in report.summary_path.read_text(encoding='utf-8').splitlines()
        if line.startswith('- **Rotation:**')
    )
    assert 'claimable but unseen' in line
    assert 'notifications' in line


def test_a_family_the_state_marks_done_is_never_redispatched(
    engine_ocr: RapidOcrEngine,
    tmp_path: Path,
) -> None:
    """A stored count above the device's lower reading is still respected."""
    top = _load(TOP, engine_ocr)
    bottom = _load(BOTTOM, engine_ocr)
    roster = merge_rosters(_as_boost_roster(top), _as_boost_roster(bottom))
    state = DailyStateStore(tmp_path, clock=lambda: CAPTURED_AT)
    spec = CATALOGUE.allowed_by_key('search_for_what_you_love')
    for _ in range(spec.max_per_run):
        state.record(spec.key)

    entry = engine._next_entry(roster, state, set())

    assert entry is not None
    assert entry.key != 'search_for_what_you_love'
    assert state.count('search_for_what_you_love') == spec.max_per_run


def test_reconciliation_ignores_a_missing_roster_and_a_no_op_write(
    engine_ocr: RapidOcrEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = DailyStateStore(tmp_path, clock=lambda: CAPTURED_AT)
    roster = _as_boost_roster(_load(RECORDED_CLAIMED, engine_ocr))

    assert engine._reconcile_claimed_families(None, state, CATALOGUE, _logger()) == ()

    monkeypatch.setattr(state, 'reconcile_completion', lambda _key, _target: 0)
    assert engine._reconcile_claimed_families(roster, state, CATALOGUE, _logger()) == ()


def test_an_unreadable_state_write_leaves_the_claimed_family_settled_for_the_night(
    engine_ocr: RapidOcrEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The device badge is still the night's view when persistence fails."""
    roster = _as_boost_roster(_load(RECORDED_CLAIMED, engine_ocr))
    state = DailyStateStore(tmp_path, clock=lambda: CAPTURED_AT)

    def fail(_key: str, _target: int) -> int:
        raise OSError('state volume is read-only')

    monkeypatch.setattr(state, 'reconcile_completion', fail)
    reconciled = engine._reconcile_claimed_families(roster, state, CATALOGUE, _logger())
    settled = engine._with_settled_families(roster, state, CATALOGUE)

    assert reconciled == ()
    assert set(settled.settled_families) >= {'recently_viewed', 'sponsored_items', 'surprise_items'}
    assert settled.card_structure_failures == 0
    assert {entry.key for entry in settled.claimed_entries} == {
        'recently_viewed',
        'sponsored_items',
        'surprise_items',
    }
