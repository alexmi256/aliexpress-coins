"""Issue #178: a stale overnight coins page is not today's roster.

The day-boundary cases are measured in both directions: a stale all-claimed
frame is reloaded and the fresh roster is read, an unprovable reload is reported
and cannot complete the day, and the zero-dispatch contradiction gets exactly
one second read. The frames are derived from the recorded ``coins.png`` rather
than invented coordinates.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest

from aliexpress_coins.control.controller import Controller
from aliexpress_coins.control.popups import PopupCorpus, load_popup_corpus
from aliexpress_coins.perception.ocr import RapidOcrEngine
from aliexpress_coins.perception.snapshot import Snapshot
from aliexpress_coins.perception.state import classify
from aliexpress_coins.runner import engine
from aliexpress_coins.runner.engine import EngineResult, RunContext
from aliexpress_coins.runner.report import RunStatus
from aliexpress_coins.runner.state import DailyStateStore
from aliexpress_coins.tasks.catalogue import TaskCatalogue, load_task_catalogue
from aliexpress_coins.tasks.discovery import (
    BoostList,
    DiscoveryRoute,
    Roster,
    RosterEntry,
    enumerate_roster,
)
from aliexpress_coins.tasks.surface import Surface, classify_surface
from tests.support.frames import load_frame
from tests.test_runner_engine import CAPTURED_AT, _Capture, _coin_frame, _context, _skeleton_frame

ROOT = Path(__file__).resolve().parents[1]
STATES = ROOT / 'tests' / 'data' / 'states'


@pytest.fixture(scope='module')
def catalogue() -> TaskCatalogue:
    return load_task_catalogue(ROOT / 'specs' / 'tasks.yaml')


@pytest.fixture(scope='module')
def corpus() -> PopupCorpus:
    return load_popup_corpus(ROOT / 'specs' / 'popups.yaml')


@pytest.fixture(scope='module')
def recorded_coin() -> Snapshot:
    return load_frame(STATES / 'coins.png', ocr=RapidOcrEngine())


def _single_row_coin(fresh: Snapshot) -> Snapshot:
    """Keep the coin-page markers and only the ``Daily check-in`` task row."""
    keep = {'Coins', 'Coins credits to redeem', 'Daily coins'}
    return replace(
        fresh,
        boxes=tuple(box for box in fresh.boxes if box.text in keep or 1240 <= box.bbox[1] < 1340),
    )


def _stale(frame: Snapshot, *, progress: tuple[str, str] = ('0/6', '6/6')) -> Snapshot:
    """Turn a fresh recorded frame into yesterday's claimed shape."""
    old, new = progress
    boxes = []
    for box in frame.boxes:
        if box.text in {'GO', 'Collect'}:
            boxes.append(replace(box, text='✓'))
        elif box.text == old:
            boxes.append(replace(box, text=new))
        elif old == '0/6' and box.text == '0/2':
            boxes.append(replace(box, text='2/2'))
        else:
            boxes.append(box)
    return replace(frame, boxes=tuple(boxes))


def _mixed_stale(frame: Snapshot) -> Snapshot:
    """Yesterday's shape with some claimed rows and some still showing ``GO``."""
    boxes = []
    for box in frame.boxes:
        if box.text == 'GO' and box.bbox[1] > 1400:
            boxes.append(replace(box, text='✓'))
        elif box.text == '0/6':
            boxes.append(replace(box, text='6/6'))
        elif box.text == '0/2':
            boxes.append(replace(box, text='2/2'))
        else:
            boxes.append(box)
    return replace(frame, boxes=tuple(boxes))


def _roster(frame: Snapshot, catalogue: TaskCatalogue) -> Roster:
    return enumerate_roster(frame, catalogue, route=DiscoveryRoute.INLINE)


def _patch_open(monkeypatch: pytest.MonkeyPatch, capture: _Capture, reads: list[int]) -> None:
    """Make both discovery and observation read the next recorded frame."""

    def opening(*args: Any, **kwargs: Any) -> BoostList:
        del args, kwargs
        reads.append(capture.index)
        return BoostList(snapshot=capture.capture(), route=DiscoveryRoute.INLINE, detail='test')

    monkeypatch.setattr('aliexpress_coins.tasks.discovery.open_boost_list', opening)
    monkeypatch.setattr(engine, 'open_boost_list', opening)


def _patch_dispatch(monkeypatch: pytest.MonkeyPatch, dispatched: list[str]) -> None:
    def dispatch(current: RunContext, _controller: Controller, entry: RosterEntry) -> EngineResult:
        dispatched.append(entry.key or entry.title)
        current.state.record(entry.key or '')
        return EngineResult('completed', 'progress_badge', 'the row completed', True, {'key': entry.key})

    monkeypatch.setattr(engine, '_dispatch_entry', dispatch)


def _seed_other_families(context: RunContext, catalogue: TaskCatalogue, roster: Roster) -> None:
    present = {entry.key for entry in roster.allowed_entries if entry.key is not None}
    for spec in catalogue.allowed:
        if spec.key in present:
            continue
        for _ in range(spec.max_per_run):
            context.state.record(spec.key)


def _day_refresh(report: Any) -> list[Any]:
    return [recovery for recovery in report.recoveries if recovery.scope == 'day_boundary']


def test_a_stale_recorded_coin_page_is_refreshed_before_the_first_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
    recorded_coin: Snapshot,
) -> None:
    stale = _stale(recorded_coin)
    fresh_roster = _roster(recorded_coin, catalogue)
    assert classify_surface(stale) is Surface.ROWS_PRESENT
    assert not _roster(stale, catalogue).dispatchable_entries
    assert _roster(stale, catalogue).claimed_entries

    capture = _Capture(stale, recorded_coin, recorded_coin)
    reads: list[int] = []
    dispatched: list[str] = []
    _patch_open(monkeypatch, capture, reads)
    _patch_dispatch(monkeypatch, dispatched)
    context = _context(
        tmp_path,
        capture=capture,
        catalogue=catalogue,
        corpus=corpus,
        first_run=True,
    )
    _seed_other_families(context, catalogue, fresh_roster)

    report = engine.run_once(context)

    refresh = _day_refresh(report)[0]
    assert refresh.trigger == 'first_run_of_day'
    assert refresh.outcome == 'recovered'
    assert refresh.detail is not None
    assert 'claimed badge cleared' in refresh.detail or "yesterday's completions" in refresh.detail
    assert reads
    assert reads[0] >= 2, 'the first roster read happened before the forced reload'
    assert dispatched
    assert not [skip for skip in report.skipped if skip.reason == 'already claimed']
    assert report.roster is not None
    assert report.roster['day_refresh']['proved'] is True


def test_an_unprovable_reload_is_reported_and_cannot_complete_the_day(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
    recorded_coin: Snapshot,
) -> None:
    stale = _stale(_single_row_coin(recorded_coin))
    stale_roster = _roster(stale, catalogue)
    assert not stale_roster.dispatchable_entries
    capture = _Capture(stale)
    reads: list[int] = []
    dispatched: list[str] = []
    _patch_open(monkeypatch, capture, reads)
    _patch_dispatch(monkeypatch, dispatched)
    context = _context(
        tmp_path,
        capture=capture,
        catalogue=catalogue,
        corpus=corpus,
        first_run=True,
    )

    report = engine.run_once(context)

    refreshes = _day_refresh(report)
    assert refreshes
    assert refreshes[0].outcome == 'still_failed'
    assert refreshes[0].detail is not None
    assert 'could not be proved' in refreshes[0].detail
    assert report.roster is not None
    assert report.roster['day_refresh']['proved'] is False
    assert report.roster['day_refresh']['blocked'] is True
    assert report.roster['incomplete'] is True
    assert report.status is RunStatus.FAILED
    assert report.error is not None
    assert 'unproved frame was not used for dispatch' in report.error
    assert report.night is None
    assert context.state.snapshot().completed_night is False
    assert dispatched == []


def test_a_mixed_stale_roster_is_not_dispatched_without_refresh_proof(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
    recorded_coin: Snapshot,
) -> None:
    mixed = _mixed_stale(recorded_coin)
    mixed_roster = _roster(mixed, catalogue)
    assert mixed_roster.dispatchable_entries
    assert mixed_roster.claimed_entries
    capture = _Capture(mixed)
    dispatched: list[str] = []
    _patch_open(monkeypatch, capture, [])
    _patch_dispatch(monkeypatch, dispatched)
    context = _context(
        tmp_path,
        capture=capture,
        catalogue=catalogue,
        corpus=corpus,
        first_run=True,
    )

    report = engine.run_once(context)

    refresh = _day_refresh(report)[0]
    assert refresh.outcome == 'still_failed'
    assert report.status is RunStatus.FAILED
    assert report.roster is not None
    assert report.roster['day_refresh']['blocked'] is True
    assert dispatched == []


def test_a_rotated_second_read_is_not_reload_proof(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
    recorded_coin: Snapshot,
) -> None:
    stale = _stale(_single_row_coin(recorded_coin))
    rotated = _stale(recorded_coin)
    assert not _roster(stale, catalogue).dispatchable_entries
    assert not _roster(rotated, catalogue).dispatchable_entries
    assert _roster(stale, catalogue).titles != _roster(rotated, catalogue).titles
    capture = _Capture(stale, stale, stale, stale, rotated)
    dispatched: list[str] = []
    _patch_open(monkeypatch, capture, [])
    _patch_dispatch(monkeypatch, dispatched)
    context = _context(
        tmp_path,
        capture=capture,
        catalogue=catalogue,
        corpus=corpus,
        first_run=True,
    )

    report = engine.run_once(context)

    refreshes = _day_refresh(report)
    assert any(recovery.trigger == 'empty_day_contradiction' for recovery in refreshes)
    assert all(recovery.outcome == 'still_failed' for recovery in refreshes)
    assert report.status is RunStatus.FAILED
    assert report.roster is not None
    assert report.roster['day_refresh']['blocked'] is True
    assert dispatched == []


def test_a_zero_dispatch_first_pass_is_reloaded_and_read_once_more(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
    recorded_coin: Snapshot,
) -> None:
    stale = _stale(_single_row_coin(recorded_coin))
    fresh = _single_row_coin(recorded_coin)
    assert not _roster(stale, catalogue).dispatchable_entries
    assert _roster(fresh, catalogue).dispatchable_entries
    capture = _Capture(stale, stale, stale, stale, _skeleton_frame(), fresh)
    reads: list[int] = []
    dispatched: list[str] = []
    _patch_open(monkeypatch, capture, reads)
    _patch_dispatch(monkeypatch, dispatched)
    context = _context(
        tmp_path,
        capture=capture,
        catalogue=catalogue,
        corpus=corpus,
        first_run=True,
    )

    report = engine.run_once(context)

    triggers = [recovery.trigger for recovery in _day_refresh(report)]
    assert 'first_run_of_day' in triggers
    assert 'empty_day_contradiction' in triggers
    contradiction = next(recovery for recovery in _day_refresh(report) if recovery.trigger == 'empty_day_contradiction')
    assert contradiction.outcome == 'recovered'
    assert dispatched == ['boost_checkin']
    assert report.roster is not None
    assert report.roster['day_refresh']['blocked'] is False


def test_a_loading_frame_is_post_refresh_evidence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
    recorded_coin: Snapshot,
) -> None:
    stale = _stale(_single_row_coin(recorded_coin))
    fresh = _single_row_coin(recorded_coin)
    capture = _Capture(stale, _skeleton_frame(), fresh)
    reads: list[int] = []
    dispatched: list[str] = []
    _patch_open(monkeypatch, capture, reads)
    _patch_dispatch(monkeypatch, dispatched)
    context = _context(
        tmp_path,
        capture=capture,
        catalogue=catalogue,
        corpus=corpus,
        first_run=True,
    )
    _seed_other_families(context, catalogue, _roster(fresh, catalogue))

    report = engine.run_once(context)

    refresh = _day_refresh(report)[0]
    assert refresh.outcome == 'recovered'
    assert refresh.detail is not None
    assert 'loading frame' in refresh.detail


def test_a_cold_start_is_tried_when_the_deep_link_does_not_refresh(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
    recorded_coin: Snapshot,
) -> None:
    stale = _stale(_single_row_coin(recorded_coin))
    fresh = _single_row_coin(recorded_coin)
    # The first reload sees the same stale frame; the cold-start reload sees fresh.
    capture = _Capture(stale, stale, fresh)
    reads: list[int] = []
    dispatched: list[str] = []
    _patch_open(monkeypatch, capture, reads)
    _patch_dispatch(monkeypatch, dispatched)
    context = _context(
        tmp_path,
        capture=capture,
        catalogue=catalogue,
        corpus=corpus,
        first_run=True,
    )
    cold: list[int] = []

    def cold_start() -> None:
        cold.append(1)

    context.cold_start = cold_start
    _seed_other_families(context, catalogue, _roster(fresh, catalogue))

    report = engine.run_once(context)

    refresh = _day_refresh(report)[0]
    assert cold == [1]
    assert refresh.outcome == 'recovered'
    assert refresh.detail is not None
    assert 'cold start' in refresh.detail


def test_only_one_forced_refresh_happens_per_local_day(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
    recorded_coin: Snapshot,
) -> None:
    fresh = _single_row_coin(recorded_coin)
    stale = _stale(fresh)
    fresh_roster = _roster(fresh, catalogue)
    first_capture = _Capture(stale, _skeleton_frame(), fresh)
    first_reads: list[int] = []
    _patch_open(monkeypatch, first_capture, first_reads)
    _patch_dispatch(monkeypatch, [])
    first = _context(
        tmp_path,
        capture=first_capture,
        catalogue=catalogue,
        corpus=corpus,
        first_run=True,
    )
    _seed_other_families(first, catalogue, fresh_roster)
    engine.run_once(first)
    assert first.state.snapshot().run_count == 1

    calls: list[str] = []

    def refresh(*args: Any, **kwargs: Any) -> Any:
        calls.append(cast(str, kwargs.get('trigger')))
        raise AssertionError('a later run must not force the day-boundary refresh')

    monkeypatch.setattr(engine, '_refresh_day_boundary', refresh)
    second_capture = _Capture(_coin_frame())
    second_reads: list[int] = []
    _patch_open(monkeypatch, second_capture, second_reads)
    second = _context(
        tmp_path,
        capture=second_capture,
        catalogue=catalogue,
        corpus=corpus,
    )
    report = engine.run_once(second)

    assert calls == []
    assert not _day_refresh(report)
    assert second.state.snapshot().run_count == 3


def test_first_run_of_day_uses_the_run_count_and_yesterday_timestamp(tmp_path: Path) -> None:
    first = DailyStateStore(tmp_path / 'first', clock=lambda: CAPTURED_AT)
    assert first.first_run_of_day() is True

    first.begin_run(at=CAPTURED_AT)
    assert first.first_run_of_day() is False

    state = DailyStateStore(tmp_path / 'completion', clock=lambda: CAPTURED_AT)
    state.record('coins_quiz')
    assert state.first_run_of_day() is True

    carried = DailyStateStore(tmp_path / 'carried', clock=lambda: CAPTURED_AT)
    carried.begin_run(at=CAPTURED_AT.replace(day=21))
    assert carried.first_run_of_day() is True


def test_the_stale_frame_is_a_coins_page_with_claimed_rows(recorded_coin: Snapshot, catalogue: TaskCatalogue) -> None:
    frame = _stale(_single_row_coin(recorded_coin))
    roster = _roster(frame, catalogue)

    assert classify(frame).state.value == 'page'
    # Every catalogued row is at-target or carries a claimed marker, so this is
    # a claimed roster (closed day), not the measured entry-point summary.
    assert classify_surface(frame) is Surface.ROWS_PRESENT
    assert roster.claimed_entries
    assert roster.dispatchable_entries == ()
    assert roster.inline_summary is False
    assert roster.incomplete is False
