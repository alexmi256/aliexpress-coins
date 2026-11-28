"""Focused evidence tests for the #178 day-boundary helpers.

These exercise the branches the frame-level acceptance cases do not reach:
unreadable comparison reads, a cold start that fails, and a cold start that
still cannot reach the coins page. They call the helpers directly with frames,
so no process or device is involved.
"""

from __future__ import annotations

import json
import logging
from datetime import timedelta
from pathlib import Path
from typing import Any, cast

import pytest

from aliexpress_coins.control.controller import Controller
from aliexpress_coins.control.popups import PopupCorpus, load_popup_corpus
from aliexpress_coins.perception.errors import StateTimeout
from aliexpress_coins.perception.ocr import RapidOcrEngine
from aliexpress_coins.perception.snapshot import Snapshot
from aliexpress_coins.runner import engine
from aliexpress_coins.runner.engine import ResetResult
from aliexpress_coins.runner.errors import RunInterrupted
from aliexpress_coins.runner.report import RunReport
from aliexpress_coins.runner.safety import RunAborted
from aliexpress_coins.runner.state import DailySnapshot, DailyStateStore
from aliexpress_coins.tasks.catalogue import TaskCatalogue, load_task_catalogue
from tests.support.frames import load_frame
from tests.test_issue_178_day_boundary import (
    _roster,
    _single_row_coin,
    _stale,
)
from tests.test_runner_engine import CAPTURED_AT, _boost_frame, _Capture, _coin_frame, _context

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope='module')
def catalogue() -> TaskCatalogue:
    return load_task_catalogue(ROOT / 'specs' / 'tasks.yaml')


@pytest.fixture(scope='module')
def corpus() -> PopupCorpus:
    return load_popup_corpus(ROOT / 'specs' / 'popups.yaml')


@pytest.fixture(scope='module')
def recorded_coin() -> Snapshot:
    return load_frame(ROOT / 'tests' / 'data' / 'states' / 'coins.png', ocr=RapidOcrEngine())


def _logger() -> logging.Logger:
    return logging.getLogger('test.issue178.units')


def _report(tmp_path: Path) -> RunReport:
    return RunReport(tmp_path / 'runs', '20261122T033000Z', budget_seconds=60.0, started_at=CAPTURED_AT)


def _controller(context: Any) -> Controller:
    return cast(Controller, context.controller)


def test_unreadable_badge_reads_degrade_to_no_evidence(
    monkeypatch: pytest.MonkeyPatch,
    catalogue: TaskCatalogue,
) -> None:
    def explode(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError('the frame did not enumerate')

    monkeypatch.setattr(engine, 'enumerate_roster', explode)

    assert engine._badge_roster(_coin_frame(), catalogue) is None
    assert engine._claimed_keys(None) == frozenset()
    assert engine._visible_keys(None) == frozenset()


def test_an_unreadable_daily_count_is_still_treatable_as_claimable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
) -> None:
    context = _context(tmp_path, capture=_Capture(_coin_frame()), catalogue=catalogue, corpus=corpus)
    monkeypatch.setattr(engine, '_daily_count', lambda state, key: None)

    keys = engine._claimable_family_keys(catalogue, context.state, {})

    assert 'daily_checkin' in keys


def test_a_missing_after_frame_and_a_changed_balance_are_named(
    catalogue: TaskCatalogue,
) -> None:
    before = _coin_frame('1,240')
    after = _coin_frame('1,246')
    no_frame = ResetResult(True, 1, 'no frame', snapshot=None, history=('loading',))
    changed = ResetResult(True, 1, 'new frame', snapshot=after, history=('page',))

    assert engine._day_refresh_evidence(before, no_frame, None, catalogue) == ('loading frame',)
    evidence = engine._day_refresh_evidence(before, changed, None, catalogue)
    assert 'balance 1240 -> 1246' in evidence


def test_a_badge_disagreement_with_yesterday_is_evidence(
    catalogue: TaskCatalogue,
    recorded_coin: Snapshot,
) -> None:
    fresh = _single_row_coin(recorded_coin)
    stale = _stale(fresh)
    previous = DailySnapshot(day=CAPTURED_AT.date() - timedelta(days=1), completions={'boost_checkin': 1})
    reset = ResetResult(True, 1, 'the fresh frame', snapshot=fresh, history=('page',))

    evidence = engine._day_refresh_evidence(stale, reset, previous, catalogue)

    assert any('yesterday' in item for item in evidence)


def test_a_rotated_out_family_and_an_unreadable_after_read_are_not_evidence(
    monkeypatch: pytest.MonkeyPatch,
    catalogue: TaskCatalogue,
    recorded_coin: Snapshot,
) -> None:
    unchanged = _coin_frame()
    previous = DailySnapshot(day=CAPTURED_AT.date() - timedelta(days=1), completions={'coins_quiz': 1})
    reset = ResetResult(True, 1, 'unchanged', snapshot=unchanged, history=('page',))

    assert engine._day_refresh_evidence(unchanged, reset, previous, catalogue) == ()

    stale = _stale(_single_row_coin(recorded_coin))

    def explode(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError('the after read is unreadable')

    monkeypatch.setattr(engine, 'enumerate_roster', explode)
    unreadable = ResetResult(True, 1, 'unreadable', snapshot=stale, history=('page',))
    assert engine._day_refresh_evidence(stale, unreadable, previous, catalogue) == ()


def test_a_partial_repeatable_completion_is_not_a_claimed_badge(
    catalogue: TaskCatalogue,
) -> None:
    unchanged = _boost_frame('sponsored_items')
    previous = DailySnapshot(
        day=CAPTURED_AT.date() - timedelta(days=1),
        completions={'sponsored_items': 1},
    )
    reset = ResetResult(True, 1, 'unchanged', snapshot=unchanged, history=('page',))

    assert engine._day_refresh_evidence(unchanged, reset, previous, catalogue) == ()


def test_an_unreadable_previous_day_is_reported_not_fatal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
) -> None:
    frame = _coin_frame()
    context = _context(
        tmp_path,
        capture=_Capture(frame),
        catalogue=catalogue,
        corpus=corpus,
        first_run=True,
    )

    def explode(day: Any) -> Any:
        raise OSError('the previous day file is unreadable')

    monkeypatch.setattr(context.state, 'read_day', explode)
    monkeypatch.setattr(
        engine,
        '_reset_to_known_good',
        lambda *args, **kwargs: ResetResult(True, 1, 'same frame', surface='rows_absent', snapshot=frame),
    )

    _, result = engine._refresh_day_boundary(
        context,
        _controller(context),
        _report(tmp_path),
        frame,
        _logger(),
        trigger='first_run_of_day',
    )

    assert result.proved is False
    assert 'could not be proved' in result.detail


@pytest.mark.parametrize(
    'error',
    [StateTimeout('cold start failed'), RunInterrupted('stopped'), RuntimeError('internal bug')],
)
def test_a_failing_cold_start_is_named_or_re_raised(
    error: Exception,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
) -> None:
    frame = _coin_frame()
    context = _context(
        tmp_path,
        capture=_Capture(frame),
        catalogue=catalogue,
        corpus=corpus,
        first_run=True,
    )

    def cold_start() -> None:
        raise error

    context.cold_start = cold_start
    monkeypatch.setattr(
        engine,
        '_reset_to_known_good',
        lambda *args, **kwargs: ResetResult(True, 1, 'same frame', surface='rows_absent', snapshot=frame),
    )

    if isinstance(error, (RunInterrupted, RuntimeError)):
        with pytest.raises(type(error)):
            engine._refresh_day_boundary(
                context,
                _controller(context),
                _report(tmp_path),
                frame,
                _logger(),
                trigger='first_run_of_day',
            )
        return

    _, result = engine._refresh_day_boundary(
        context,
        _controller(context),
        _report(tmp_path),
        frame,
        _logger(),
        trigger='first_run_of_day',
    )
    assert result.proved is False
    assert 'cold start failed' in result.detail


def test_a_cold_start_without_evidence_is_reported(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
) -> None:
    frame = _coin_frame()
    context = _context(
        tmp_path,
        capture=_Capture(frame),
        catalogue=catalogue,
        corpus=corpus,
        first_run=True,
    )
    context.cold_start = lambda: None
    monkeypatch.setattr(
        engine,
        '_reset_to_known_good',
        lambda *args, **kwargs: ResetResult(True, 1, 'same frame', surface='rows_absent', snapshot=frame),
    )

    _, result = engine._refresh_day_boundary(
        context,
        _controller(context),
        _report(tmp_path),
        frame,
        _logger(),
        trigger='first_run_of_day',
    )

    assert result.proved is False
    assert result.cold_start is True
    assert 'cold start was tried' in result.detail


def test_a_cold_start_that_also_cannot_reach_the_page_aborts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
) -> None:
    frame = _coin_frame()
    context = _context(
        tmp_path,
        capture=_Capture(frame),
        catalogue=catalogue,
        corpus=corpus,
        first_run=True,
    )
    context.cold_start = lambda: None
    monkeypatch.setattr(
        engine,
        '_reset_to_known_good',
        lambda *args, **kwargs: ResetResult(False, engine.RESET_ATTEMPTS, 'not proven', snapshot=frame),
    )

    with pytest.raises(RunAborted):
        engine._refresh_day_boundary(
            context,
            _controller(context),
            _report(tmp_path),
            frame,
            _logger(),
            trigger='first_run_of_day',
        )


def test_a_row_without_an_executor_does_not_suppress_the_contradiction(
    tmp_path: Path,
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
) -> None:
    frame = _boost_frame('shortcut')
    roster = _roster(frame, catalogue)
    assert roster.dispatchable_entries
    context = _context(
        tmp_path,
        capture=_Capture(frame),
        catalogue=catalogue,
        corpus=corpus,
        first_run=True,
    )

    assert engine._empty_day_contradiction(roster, context.state, catalogue) is True


def test_an_unreadable_state_cannot_be_called_a_contradiction(
    catalogue: TaskCatalogue,
    recorded_coin: Snapshot,
) -> None:
    class _BrokenState:
        def snapshot(self) -> DailySnapshot:
            raise OSError('state is unreadable')

    roster = _roster(_stale(_single_row_coin(recorded_coin)), catalogue)

    assert engine._empty_day_contradiction(roster, cast(Any, _BrokenState()), catalogue) is False


def test_read_day_can_load_a_previous_day_without_replacing_today(tmp_path: Path) -> None:
    yesterday = CAPTURED_AT - timedelta(days=1)
    old = DailyStateStore(tmp_path, clock=lambda: yesterday)
    old.begin_run(at=yesterday)
    today = DailyStateStore(tmp_path, clock=lambda: CAPTURED_AT)

    previous = today.read_day(yesterday.date())

    assert previous is not None
    assert previous.day == yesterday.date()
    assert today.snapshot().day == CAPTURED_AT.date()


def test_first_run_of_day_handles_a_missing_and_a_timezone_naive_timestamp(tmp_path: Path) -> None:
    today = CAPTURED_AT.date()
    path = tmp_path / f'daily-{today.isoformat()}.json'
    base = {
        'schema': 1,
        'date': today.isoformat(),
        'completions': {},
        'last_balance': None,
        'last_balance_verified': None,
        'run_count': 1,
        'completed_night': False,
        'acted_unverified': [],
        'last_night': None,
    }
    path.write_text(json.dumps({**base, 'last_run_at': None}), encoding='utf-8')

    missing = DailyStateStore(tmp_path, clock=lambda: CAPTURED_AT)
    assert missing.first_run_of_day() is True

    naive = '2026-11-22T03:30:00'
    path.write_text(json.dumps({**base, 'last_run_at': naive}), encoding='utf-8')
    same_day = DailyStateStore(tmp_path, clock=lambda: CAPTURED_AT)
    assert same_day.first_run_of_day() is False
