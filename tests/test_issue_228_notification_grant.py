"""Issue #228: an ungrantable notification row is named, not billed.

The restyled 2026-12-04 row asks for ``POST_NOTIFICATIONS``. When the app's
prompt has no measurable grant control, the executor uses the documented adb
grant and proves the row cleared on a forced re-entry. This test pins the engine
half of the contract: the cause is ``notification_grant_unavailable``, it is not
retryable, and it does not spend the family's attempt or blacklist it.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from aliexpress_coins.control.controller import Controller
from aliexpress_coins.control.popups import PopupCorpus, load_popup_corpus
from aliexpress_coins.runner import engine
from aliexpress_coins.runner.failures import FailureCode, failure
from aliexpress_coins.tasks.catalogue import TaskCatalogue, load_task_catalogue
from aliexpress_coins.tasks.discovery import DiscoveryRoute, Roster, RosterEntry, enumerate_roster
from aliexpress_coins.tasks.surface import Surface, SurfaceRoute
from tests.test_runner_engine import (
    ROOT,
    _boost_frame,
    _Capture,
    _coin_frame,
    _context,
    _entry,
    _seed_other_families,
    _surface,
)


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


def test_a_grant_failure_is_named_non_retryable_and_not_billed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    roster: Roster,
    catalogue: TaskCatalogue,
    corpus: PopupCorpus,
) -> None:
    entry = _entry(roster, 'notifications')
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
        return engine.EngineResult(
            'failed',
            'grant_unavailable',
            'the documented adb notification grant failed: java.lang.SecurityException',
            False,
            {'key': current.key, 'taps': [{'label': 'GO'}]},
            failure=failure(FailureCode.NOTIFICATION_GRANT_UNAVAILABLE, detail='the grant could not be obtained'),
        )

    monkeypatch.setattr(engine, '_dispatch_entry', dispatch)

    report = engine.run_once(context)

    assert [task.outcome for task in report.tasks] == ['failed']
    assert report.tasks[0].code == FailureCode.NOTIFICATION_GRANT_UNAVAILABLE.value
    assert report.attempts == {}
    assert report.blacklist == {}
    assert context.state.is_blacklisted('notifications') is False
    assert context.state.count('notifications') == 0
    summary = report.summary_path.read_text(encoding='utf-8')
    assert FailureCode.NOTIFICATION_GRANT_UNAVAILABLE.value in summary
    assert '**Attempts per task:** none' in summary
    assert '**Blacklist:** none' in summary
