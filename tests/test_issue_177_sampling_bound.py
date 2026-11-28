"""Issue #177: derive the sampling backstop from the catalogue, not the pass budget.

The night's completion proof is coverage of the claimable set (#165). A sample
bound borrowed from ``max_passes`` can cut sampling off while the union is still
growing, so these tests prove three things: the bound comes from the catalogue,
a rotation longer than twelve samples keeps going until coverage, and a backstop
that does stop mid-growth is a distinct night outcome rather than a generic
incomplete read.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import pytest

from aliexpress_coins.control.controller import Controller
from aliexpress_coins.control.popups import PopupCorpus, load_popup_corpus
from aliexpress_coins.runner import engine
from aliexpress_coins.runner.engine import EngineResult, RunContext
from aliexpress_coins.runner.report import RunStatus
from aliexpress_coins.runner.state import NightOutcome
from aliexpress_coins.tasks.catalogue import TaskCatalogue
from aliexpress_coins.tasks.discovery import RosterEntry
from tests.test_issue_149_rotation import _observation, _ScriptedObserver
from tests.test_issue_166_task_budget import _catalogue, _roster, _spec
from tests.test_runner_engine import _Capture, _Clock, _coin_frame, _context

ROOT = Path(__file__).resolve().parents[1]
CORPUS: PopupCorpus = load_popup_corpus(ROOT / 'specs' / 'popups.yaml')


def _families(count: int) -> TaskCatalogue:
    return _catalogue(*(_spec(f'family_{index}', f'Daily task {index}') for index in range(1, count + 1)))


def _rotation(report: Any) -> dict[str, Any]:
    return cast(dict[str, Any], cast(dict[str, Any], report.roster)['rotation'])


class _AdvancingObserver:
    """Replay observations and move the injected clock on each fresh open."""

    def __init__(self, observer: _ScriptedObserver, clock: _Clock, step: float) -> None:
        self._observer = observer
        self._clock = clock
        self._step = step

    @property
    def roster(self) -> Any:
        return self._observer.roster

    @property
    def sequence(self) -> int:
        return self._observer.sequence

    def observe(self, *_args: object, **_kwargs: object) -> Any:
        self._clock.value += self._step
        return self._observer.observe()


def test_the_sampling_bound_is_derived_from_the_catalogue_not_the_pass_budget() -> None:
    # A catalogue larger than max_passes must not be clamped by it. The legacy
    # keyword arguments are accepted but deliberately ignored (#177).
    limit = engine._coverage_sample_limit(
        claimable_families=17,
        max_passes=12,
        task_limit=12,
    )

    assert limit == 17 * engine.COVERAGE_SAMPLES_PER_FAMILY
    assert limit > 12
    assert engine._coverage_sample_limit(claimable_families=1) == engine.COVERAGE_SAMPLES_PER_FAMILY
    assert engine._coverage_sample_limit(claimable_families=0) == engine.MIN_COVERAGE_SAMPLES
    assert engine._coverage_sample_limit() == engine.MAX_COVERAGE_SAMPLES

    with pytest.raises(ValueError, match='must not be negative'):
        engine._coverage_sample_limit(claimable_families=-1)


def test_a_clean_unreadable_history_and_bound_detail_need_no_missing_suffix() -> None:
    tracker = engine._CoverageTracker(sample_limit=4)
    tracker.samples = 2
    tracker.attempts = 2
    tracker.last_readable = True
    tracker.seen_keys = {'coins_quiz'}

    tracker.stop_reason = 'unreadable_history'
    assert tracker.stop_detail(('coins_quiz',)) == 'an earlier sample was unreadable (2 readable sample(s))'

    tracker.stop_reason = 'total_sample_bound'
    detail = tracker.stop_detail(('coins_quiz',))
    assert 'claimable but unseen' not in detail


@pytest.mark.slow
def test_a_rotation_longer_than_the_old_bound_keeps_sampling_until_coverage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    catalogue = _families(17)
    titles = tuple(f'Daily task {index}' for index in range(1, 18))
    initial, initial_frame = _roster(catalogue, (titles[0],))
    observations = []
    for index, title in enumerate(titles[1:], start=2):
        roster, _ = _roster(catalogue, (title,))
        observations.append(_observation(index, roster))
    scripted = _ScriptedObserver(initial, observations)
    monkeypatch.setattr(engine, 'discover_roster', lambda *args, **kwargs: initial)
    monkeypatch.setattr(engine, '_observe', lambda *args, **kwargs: scripted.observe())
    context = _context(
        tmp_path,
        capture=_Capture(initial_frame, _coin_frame()),
        catalogue=catalogue,
        corpus=CORPUS,
    )
    context.observer = cast(Any, scripted)
    for index in range(1, 17):
        context.state.record(f'family_{index}')

    dispatched: list[str] = []

    def dispatch(_context: RunContext, _controller: Controller, entry: RosterEntry) -> EngineResult:
        dispatched.append(entry.key or '')
        _context.state.record(entry.key or '')
        return EngineResult('completed', 'progress_badge', 'the row moved', True, {'key': entry.key})

    monkeypatch.setattr(engine, '_dispatch_entry', dispatch)

    report = engine.run_once(context)

    rotation = _rotation(report)
    assert rotation['sample_bound'] == 17 * engine.COVERAGE_SAMPLES_PER_FAMILY
    assert rotation['sample_bound'] > 12
    assert rotation['samples'] >= 17
    assert rotation['stopping_reason'] == 'coverage_reached'
    assert dispatched == ['family_17']
    assert context.state.snapshot().completed_night is True
    assert report.status is RunStatus.COMPLETED


@pytest.mark.parametrize(
    ('denied_titles', 'last_growth'),
    [
        (('Merge Boss', 'Shelf Shuffle', 'GoGo Match'), 1),
        (('Merge Boss', 'Shelf Shuffle', 'Play & Earn'), 0),
    ],
)
@pytest.mark.slow
def test_hitting_the_total_ceiling_before_stability_is_its_own_night_outcome(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    denied_titles: tuple[str, ...],
    last_growth: int,
) -> None:
    # Make the absolute backstop the binding limit while the required family
    # stays unseen. The second case repeats a family on the final sample, so the
    # ceiling lands before stability is proven rather than on a growth sample.
    monkeypatch.setattr(engine, 'MAX_COVERAGE_SAMPLES', 4)
    catalogue = _families(3)
    initial, initial_frame = _roster(catalogue, ('Play & Earn',))
    observations = [
        _observation(index, _roster(catalogue, (title,))[0]) for index, title in enumerate(denied_titles, start=2)
    ]
    scripted = _ScriptedObserver(initial, observations)
    monkeypatch.setattr(engine, 'discover_roster', lambda *args, **kwargs: initial)
    monkeypatch.setattr(engine, '_observe', lambda *args, **kwargs: scripted.observe())
    context = _context(
        tmp_path,
        capture=_Capture(initial_frame, _coin_frame()),
        catalogue=catalogue,
        corpus=CORPUS,
    )
    context.observer = cast(Any, scripted)
    context.state.record('family_1')
    context.state.record('family_2')

    report = engine.run_once(context)

    rotation = _rotation(report)
    assert rotation['sample_bound'] == 4
    assert rotation['stopping_reason'] == 'total_sample_bound'
    assert rotation['growing_at_bound'] is True
    assert rotation['growth'][-1] == last_growth
    assert report.night is not None
    assert report.night['outcome'] == 'sample_bound_mid_growth'
    assert report.night['outcome'] != 'incomplete_roster'
    snapshot = context.state.snapshot()
    assert snapshot.completed_night is False
    assert snapshot.last_night is not None
    assert snapshot.last_night.outcome is NightOutcome.SAMPLE_BOUND_MID_GROWTH
    line = next(
        line
        for line in report.summary_path.read_text(encoding='utf-8').splitlines()
        if line.startswith('- **Rotation:**')
    )
    assert 'bound hit mid-growth' in line
    assert 'new families per sample' in line


@pytest.mark.slow
def test_the_wall_clock_still_ends_a_pathological_sampling_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    catalogue = _families(10)
    initial, initial_frame = _roster(catalogue, ())
    titles = (
        'Play & Earn',
        'Merge Boss',
        'Shelf Shuffle',
        'GoGo Match',
        'Convert water',
        'Convert diamonds',
        'Convert energy',
        'Prize Land',
    )
    observations = [_observation(index, _roster(catalogue, (title,))[0]) for index, title in enumerate(titles, start=2)]
    scripted = _ScriptedObserver(initial, observations)
    clock = _Clock()
    observer = _AdvancingObserver(scripted, clock, step=0.2)
    monkeypatch.setattr(engine, 'discover_roster', lambda *args, **kwargs: initial)
    monkeypatch.setattr(engine, '_observe', lambda *args, **kwargs: observer.observe())
    context = _context(
        tmp_path,
        capture=_Capture(initial_frame, _coin_frame()),
        catalogue=catalogue,
        corpus=CORPUS,
        clock=clock,
        budget=1.0,
    )
    context.observer = cast(Any, observer)

    report = engine.run_once(context)

    rotation = _rotation(report)
    assert report.status is RunStatus.BUDGET
    assert report.detail is not None
    assert 'wall-clock budget' in report.detail
    assert rotation['sample_bound'] == 30
    assert rotation['samples'] < rotation['sample_bound']
    assert rotation['stopping_reason'] == 'run_ended'
    assert context.state.snapshot().completed_night is False
