"""Issue #202: a skeleton is a load wait, not a surface.

The 2026-12-03 run aborted on the app's skeleton loader and later billed four
failed attempts to two families whose destination pages never rendered. These
tests pin the three behaviours the pipeline was missing: the captured skeletons
classify as ``LOADING``, the safety guard ignores that state for the unexpected
streak, and a browse destination that never paints is reported as
``surface_incomplete`` without spending an attempt or blacklisting the family.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from pathlib import Path

import pytest
from PIL import Image

from aliexpress_coins.control.controller import Controller
from aliexpress_coins.control.popups import PopupCorpus, load_popup_corpus
from aliexpress_coins.perception.artifacts import ArtifactStore
from aliexpress_coins.perception.geometry import DeviceGeometry
from aliexpress_coins.perception.ocr import RapidOcrEngine
from aliexpress_coins.perception.snapshot import Snapshot
from aliexpress_coins.perception.state import ScreenState, classify
from aliexpress_coins.runner import engine
from aliexpress_coins.runner.failures import FailureCode, failure
from aliexpress_coins.runner.report import RunReport, RunStatus
from aliexpress_coins.runner.safety import AbortCode, RunAborted, SafetyGuard, _screen_report
from aliexpress_coins.tasks.browse import PAGE_DID_NOT_LOAD, BrowseOutcome, run_browse_task
from aliexpress_coins.tasks.catalogue import TaskCatalogue, load_task_catalogue
from aliexpress_coins.tasks.discovery import DiscoveryRoute, Roster, RosterEntry, enumerate_roster
from aliexpress_coins.tasks.surface import Surface, SurfaceRoute, classify_surface
from tests.test_runner_engine import (
    CAPTURED_AT,
    _boost_frame,
    _box,
    _Capture,
    _coin_frame,
    _context,
    _entry,
    _seed_other_families,
    _snapshot,
    _surface,
)
from tests.test_tasks_browse import (
    _boost_frame as _browse_boost_frame,
)
from tests.test_tasks_browse import (
    _coin_frame as _browse_coin_frame,
)
from tests.test_tasks_browse import (
    _controller,
    _destination,
    _state,
    _SteppingClock,
    _World,
)
from tests.test_tasks_browse import (
    _entry as _browse_entry,
)

ROOT = Path(__file__).resolve().parents[1]
STATES = ROOT / 'tests' / 'data' / 'states'
SKELETON_FIXTURES = ('skeleton_sponsored_issue_202.png', 'skeleton_shopping_issue_202.png')


def _load_snapshot(path: Path, ocr: RapidOcrEngine) -> Snapshot:
    with Image.open(path) as opened:
        image = opened.convert('RGB')
    return Snapshot(
        image=image,
        boxes=ocr.read(image),
        captured_at=CAPTURED_AT,
        geometry=DeviceGeometry.from_frame(image.width, image.height, density=240, sdk=35),
    )


@pytest.fixture(scope='module')
def ocr() -> RapidOcrEngine:
    return RapidOcrEngine()


@pytest.fixture(scope='module')
def skeletons(ocr: RapidOcrEngine) -> tuple[Snapshot, ...]:
    return tuple(_load_snapshot(STATES / name, ocr) for name in SKELETON_FIXTURES)


@pytest.fixture(scope='module')
def catalogue() -> TaskCatalogue:
    return load_task_catalogue(ROOT / 'specs' / 'tasks.yaml')


@pytest.fixture(scope='module')
def corpus() -> PopupCorpus:
    return load_popup_corpus(ROOT / 'specs' / 'popups.yaml')


@pytest.fixture
def roster(catalogue: TaskCatalogue) -> Roster:
    return replace(
        enumerate_roster(_boost_frame(), catalogue, route=DiscoveryRoute.BOOST),
        surface_variant=Surface.BOOST_PAGE,
        routes_taken=(SurfaceRoute.SHORTCUT,),
    )


@pytest.mark.slow
def test_the_captured_skeletons_are_loading_without_app_content(skeletons: tuple[Snapshot, ...]) -> None:
    for snapshot in skeletons:
        classification = classify(snapshot)

        assert classification.state is ScreenState.LOADING, classification.describe()
        assert classification.evidence[0].signal == 'skeleton'
        # The only OCR boxes are the status-bar clock and the taskbar badge;
        # the detector must not depend on either string.
        assert all(
            box.center[1] < snapshot.height * 0.03 or box.center[1] > snapshot.height * 0.90 for box in snapshot.boxes
        )


@pytest.mark.slow
def test_loaded_pages_and_a_blank_frame_are_not_loading(ocr: RapidOcrEngine) -> None:
    loaded = _load_snapshot(STATES / 'coins.png', ocr)
    sheet = _load_snapshot(ROOT / 'tests' / 'data' / 'flows' / 'earn_more_coins_issue_183_sheet.png', ocr)
    blank = _load_snapshot(STATES / 'blank_webview.png', ocr)

    assert classify(loaded).state is ScreenState.PAGE
    assert classify(sheet).state is ScreenState.PAGE
    assert classify(blank).state is ScreenState.ERROR
    assert all(classify(snapshot).state is not ScreenState.LOADING for snapshot in (loaded, sheet, blank))


def test_a_stray_content_glyph_on_low_contrast_structure_is_still_loading(
    skeletons: tuple[Snapshot, ...],
) -> None:
    stray = replace(skeletons[0], boxes=(_box('日', 500, 900, 560, 960),))

    classification = classify(stray)

    assert classification.state is ScreenState.LOADING
    assert classification.evidence[0].signal == 'skeleton'


def test_three_loading_frames_never_abort_the_run(skeletons: tuple[Snapshot, ...]) -> None:
    guard = SafetyGuard()

    for snapshot in skeletons:
        guard.inspect(snapshot)
        guard.inspect(snapshot)
        guard.inspect(snapshot)

    assert guard.streak == 0


def test_loading_between_two_unexpected_frames_neither_advances_nor_resets(
    skeletons: tuple[Snapshot, ...],
) -> None:
    guard = SafetyGuard()
    unknown = _unknown_frame()

    guard.inspect(unknown)
    guard.inspect(unknown)
    guard.inspect(skeletons[0])
    assert guard.streak == 2

    with pytest.raises(RunAborted) as raised:
        guard.inspect(unknown)

    assert raised.value.code is AbortCode.UNEXPECTED_SCREEN
    assert '3 times' in raised.value.reason


def test_the_guard_attaches_the_aborting_frame_to_a_real_abort() -> None:
    guard = SafetyGuard()
    frame = _unknown_frame()

    guard.inspect(frame)
    guard.inspect(frame)
    with pytest.raises(RunAborted) as raised:
        guard.inspect(frame)

    assert raised.value.code is AbortCode.UNEXPECTED_SCREEN
    assert raised.value.snapshot is frame


def test_loading_is_ignored_inside_a_task_too(skeletons: tuple[Snapshot, ...]) -> None:
    guard = SafetyGuard()
    unknown = _unknown_frame()

    def inspect() -> None:
        with guard.task('browse'):
            guard.inspect(unknown)
            guard.inspect(unknown)
            guard.inspect(skeletons[0])
            assert guard.streak == 2
            guard.inspect(unknown)

    with pytest.raises(RunAborted) as raised:
        inspect()

    assert raised.value.code is AbortCode.UNEXPECTED_SCREEN


@pytest.mark.slow
def test_a_skeleton_that_settles_lets_the_browse_task_proceed(
    skeletons: tuple[Snapshot, ...],
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
    tmp_path: Path,
) -> None:
    skeleton = skeletons[0]
    world = _World(
        series={
            'boost': (_browse_boost_frame(),),
            'destination': (
                skeleton,
                skeleton,
                _destination(chip='12s'),
                _destination(chip='12s'),
                _destination(chip='6s'),
                _destination(chip=None, collect=True),
                _destination(chip=None, collect=True),
            ),
            'collected': (_destination(chip=None),),
            'coins': (_browse_coin_frame(),),
            'boost_after': (_browse_boost_frame(badge='1/6'),),
        },
        transitions={
            ('boost', 'go'): 'destination',
            ('destination', 'collect'): 'collected',
            ('coins', 'earn more'): 'boost_after',
        },
    )
    clock = _SteppingClock()
    state = _state(tmp_path)

    result = run_browse_task(
        _controller(world, world.frame),
        world.capture,
        corpus,
        state,
        _browse_entry(catalogue),
        navigate=world.navigate,
        arrival_timeout=4.0,
        load_timeout=1.0,
        chip_interval=0.5,
        return_timeout=2.0,
        return_interval=0.5,
        clock=clock,
        sleep=clock.sleep,
    )

    assert result.outcome is BrowseOutcome.COMPLETED
    assert result.verification == 'progress_advanced'
    assert result.arrival is not None
    assert result.arrival.history[:2] == ('loading', 'loading')
    assert result.returned is True
    assert state.count('sponsored_items') == 1


@pytest.mark.slow
def test_a_skeleton_that_never_settles_is_surface_incomplete_not_an_attempt(
    skeletons: tuple[Snapshot, ...],
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
    tmp_path: Path,
) -> None:
    skeleton = skeletons[0]
    world = _World(
        series={
            'boost': (_browse_boost_frame(),),
            'destination': (skeleton,),
            'coins': (_browse_coin_frame(),),
        },
        transitions={('boost', 'go'): 'destination'},
    )
    clock = _SteppingClock()
    state = _state(tmp_path)

    result = run_browse_task(
        _controller(world, world.frame),
        world.capture,
        corpus,
        state,
        _browse_entry(catalogue),
        navigate=world.navigate,
        arrival_timeout=2.0,
        load_timeout=1.0,
        chip_interval=0.5,
        return_timeout=2.0,
        return_interval=0.5,
        clock=clock,
        sleep=clock.sleep,
    )

    assert result.outcome is BrowseOutcome.SURFACE_INCOMPLETE
    assert result.verification == PAGE_DID_NOT_LOAD
    assert result.completed is False
    assert result.failed is False
    assert result.recorded is False
    assert result.presses == 1
    assert result.taps
    assert result.arrival is not None
    assert result.arrival.never_rendered is True
    assert 'loading' in result.arrival.history
    assert result.returned is True
    assert 'route=shortcut' in result.detail
    assert 'no readable labels' in result.detail or 'read=' in result.detail
    assert state.count('sponsored_items') == 0

    normalised = engine._from_executor(result)
    assert normalised.failure is not None
    assert normalised.failure.code is FailureCode.SURFACE_INCOMPLETE


@pytest.mark.slow
def test_the_engine_refunds_an_unrendered_page_and_does_not_blacklist(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    roster: Roster,
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
) -> None:
    entry = _entry(roster, 'sponsored_items')
    single = replace(roster, entries=(entry,))
    frame = _boost_frame()
    _surface(monkeypatch, single, frame)
    context = _context(
        tmp_path,
        capture=_Capture(frame, _coin_frame()),
        catalogue=catalogue,
        corpus=corpus,
        start_normalisation=False,
        task_recovery=False,
    )
    _seed_other_families(context, catalogue, single)

    def dispatch(_context: engine.RunContext, _controller: Controller, current: RosterEntry) -> engine.EngineResult:
        key = current.key or ''
        return engine.EngineResult(
            'surface_incomplete',
            PAGE_DID_NOT_LOAD,
            'the page opened by GO never rendered; no task attempt was consumed',
            False,
            {'key': key},
            failure=failure(FailureCode.SURFACE_INCOMPLETE, detail='the destination never rendered'),
        )

    monkeypatch.setattr(engine, '_dispatch_entry', dispatch)

    report = engine.run_once(context)

    assert [task.outcome for task in report.tasks] == ['surface_incomplete']
    assert report.tasks[0].verification == PAGE_DID_NOT_LOAD
    assert report.tasks[0].code == FailureCode.SURFACE_INCOMPLETE.value
    assert report.attempts == {}
    assert report.blacklist == {}
    assert context.state.is_blacklisted('sponsored_items') is False
    day = context.state.snapshot()
    assert day.completed_night is False
    assert day.last_night is not None
    assert day.last_night.outcome.value == 'retryable_failures'
    summary = report.summary_path.read_text(encoding='utf-8')
    assert 'surface_incomplete' in summary
    assert PAGE_DID_NOT_LOAD in summary
    assert '**Attempts per task:** none' in summary
    assert '**Blacklist:** none' in summary


def test_an_abort_path_keeps_the_frame_that_triggered_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    roster: Roster,
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
) -> None:
    single = replace(roster, entries=(_entry(roster, 'coins_quiz'),))
    frame = _boost_frame('coins_quiz')
    _surface(monkeypatch, single, frame)
    context = _context(
        tmp_path,
        capture=_Capture(frame, _coin_frame()),
        catalogue=catalogue,
        corpus=corpus,
        start_normalisation=False,
        task_recovery=False,
    )
    _seed_other_families(context, catalogue, single)
    screen = _screen_report(frame, classify(frame).state, classify_surface(frame))

    def dispatch(_context: engine.RunContext, _controller: Controller, _entry: object) -> engine.EngineResult:
        raise RunAborted(
            code=AbortCode.DANGEROUS_CONTROL,
            reason='a test control appeared',
            screen=screen,
            snapshot=frame,
        )

    monkeypatch.setattr(engine, '_dispatch_entry', dispatch)

    report = engine.run_once(context)

    assert report.status is RunStatus.ABORTED
    assert report.shots['failure'] == 'shots/failure.png'
    assert (report.run_dir / 'shots' / 'failure.png').is_file()
    assert report.abort is not None
    assert report.abort['code'] == AbortCode.DANGEROUS_CONTROL.value


def test_an_abort_frame_is_not_rewritten_when_a_failure_shot_exists(
    tmp_path: Path,
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
) -> None:
    frame = _coin_frame()
    context = _context(tmp_path, capture=_Capture(frame), catalogue=catalogue, corpus=corpus)
    report = RunReport(tmp_path / 'runs', 'run-1', budget_seconds=60.0, started_at=CAPTURED_AT)
    report.record_shot('failure', report.run_dir / 'shots' / 'failure.png')
    screen = _screen_report(frame, classify(frame).state, classify_surface(frame))

    engine._record_abort_frame(
        context,
        report,
        ArtifactStore(report.runs_dir, report.run_id),
        logging.getLogger('test.issue_202'),
        abort=RunAborted(code=AbortCode.BALANCE_DECREASED, reason='test', screen=screen, snapshot=frame),
    )

    assert report.artifact_errors == []


def test_an_abort_without_a_snapshot_falls_back_to_a_capture(
    tmp_path: Path,
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
) -> None:
    frame = _coin_frame()
    context = _context(tmp_path, capture=_Capture(frame), catalogue=catalogue, corpus=corpus)
    report = RunReport(tmp_path / 'runs', 'run-2', budget_seconds=60.0, started_at=CAPTURED_AT)
    screen = _screen_report(frame, classify(frame).state, classify_surface(frame))

    engine._record_abort_frame(
        context,
        report,
        ArtifactStore(report.runs_dir, report.run_id),
        logging.getLogger('test.issue_202'),
        abort=RunAborted(code=AbortCode.BALANCE_DECREASED, reason='test', screen=screen),
    )

    assert report.shots['failure'] == 'shots/failure.png'
    assert (report.run_dir / 'shots' / 'failure.png').is_file()


def test_an_abort_fallback_capture_is_not_allowed_to_replace_the_abort(
    tmp_path: Path,
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
) -> None:
    frame = _coin_frame()
    context = _context(tmp_path, capture=_Capture(frame), catalogue=catalogue, corpus=corpus)
    report = RunReport(tmp_path / 'runs', 'run-3', budget_seconds=60.0, started_at=CAPTURED_AT)
    screen = _screen_report(frame, classify(frame).state, classify_surface(frame))
    abort = RunAborted(code=AbortCode.BALANCE_DECREASED, reason='first', screen=screen)
    again = RunAborted(code=AbortCode.UNEXPECTED_SCREEN, reason='second', screen=screen)
    context.capture = lambda: (_ for _ in ()).throw(again)

    engine._record_abort_frame(
        context,
        report,
        ArtifactStore(report.runs_dir, report.run_id),
        logging.getLogger('test.issue_202'),
        abort=abort,
    )

    assert report.artifact_errors == ['abort frame: second']
    assert 'failure' not in report.shots


def test_a_second_unrendered_page_keeps_the_attempts_already_spent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    roster: Roster,
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
) -> None:
    single = replace(roster, entries=(_entry(roster, 'sponsored_items'),))
    frame = _boost_frame()
    _surface(monkeypatch, single, frame)
    context = _context(
        tmp_path,
        capture=_Capture(frame, _coin_frame()),
        catalogue=catalogue,
        corpus=corpus,
        start_normalisation=False,
        task_recovery=False,
    )
    _seed_other_families(context, catalogue, single)
    calls = 0

    def dispatch(_context: engine.RunContext, _controller: Controller, current: RosterEntry) -> engine.EngineResult:
        nonlocal calls
        calls += 1
        key = current.key or ''
        if calls == 1:
            return engine.EngineResult(
                'failed',
                'no_change',
                'the first attempt produced no change',
                False,
                {'key': key},
                failure=failure(FailureCode.TASK_UNVERIFIED, detail='the first attempt produced no change'),
            )
        return engine.EngineResult(
            'surface_incomplete',
            PAGE_DID_NOT_LOAD,
            'the page opened by GO never rendered; no task attempt was consumed',
            False,
            {'key': key},
            failure=failure(FailureCode.SURFACE_INCOMPLETE, detail='the destination never rendered'),
        )

    monkeypatch.setattr(engine, '_dispatch_entry', dispatch)

    report = engine.run_once(context)

    assert calls == 2
    assert report.attempts == {'sponsored_items': 1}
    assert report.blacklist == {}
    assert [task.outcome for task in report.tasks] == ['failed', 'surface_incomplete']


def _unknown_frame() -> Snapshot:
    return _snapshot(
        *(_box('Mystery panel', 60 + index * 20, 300 + index * 90, 400, 370 + index * 90) for index in range(8))
    )
