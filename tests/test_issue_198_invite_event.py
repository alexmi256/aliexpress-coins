"""Issue #198: an invite-only event destination must not erase a real credit.

The recorded ``Check in to win Shopping credits`` tap landed on the
``World Tour Go`` page, whose body says the event is invite-only. That page was
classified ``unknown``, three identical captures aborted the task, and the run
recorded ``task_unverified`` even though the sheet showed the row claimed and the
balance had moved.

These tests replay the recorded 2026-12-01/02 frames through the real browse
executor, the real safety guard and the real day-state path. The event frame is a
known destination; the post-attempt sheet decides the outcome. A claimed row
settles the task from ``row_claimed`` evidence, while a sheet that still offers a
live ``GO`` keeps the task failed and the row claimable.
"""

from __future__ import annotations

import random
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest

from aliexpress_coins.control.controller import Controller
from aliexpress_coins.control.popups import PopupCorpus, load_popup_corpus
from aliexpress_coins.perception.ocr import RapidOcrEngine
from aliexpress_coins.perception.snapshot import Snapshot
from aliexpress_coins.perception.state import ScreenState, classify, has_invite_event_markers
from aliexpress_coins.runner import engine
from aliexpress_coins.runner.engine import RunContext
from aliexpress_coins.runner.safety import SafetyGuard
from aliexpress_coins.tasks.catalogue import TaskCatalogue, load_task_catalogue
from aliexpress_coins.tasks.discovery import DiscoveryRoute, Roster, enumerate_roster
from aliexpress_coins.tasks.surface import Surface, SurfaceRoute, classify_surface
from tests.support.frames import load_frame
from tests.test_runner_engine import _context, _seed_other_families
from tests.test_tasks_browse import _box, _RecordingDevice, _snapshot, _SteppingClock, _World

ROOT = Path(__file__).resolve().parents[1]
FLOWS = ROOT / 'tests' / 'data' / 'flows'
CATALOGUE: TaskCatalogue = load_task_catalogue(ROOT / 'specs' / 'tasks.yaml')
CORPUS: PopupCorpus = load_popup_corpus(ROOT / 'specs' / 'popups.yaml')
CHECKIN = 'shopping_credits_checkin'
TITLE = 'Check in to win Shopping credits'
SUBTITLE = "Don't forget to check in today!"
LIVE_SHEET = FLOWS / 'earn_more_coins_issue_189_sheet_bottom.png'
CLAIMED_SHEET = FLOWS / 'shopping_credits_checkin_issue_198_claimed.png'
INVITE_PAGE = FLOWS / 'invite_only_event_issue_198.png'
COIN_PAGE = ROOT / 'tests' / 'data' / 'states' / 'coins.png'


@pytest.fixture(scope='module')
def recorded() -> dict[str, Snapshot]:
    ocr = RapidOcrEngine()
    return {
        'live': load_frame(LIVE_SHEET, ocr=ocr),
        'claimed': load_frame(CLAIMED_SHEET, ocr=ocr),
        'invite': load_frame(INVITE_PAGE, ocr=ocr),
        'coin': load_frame(COIN_PAGE, ocr=ocr),
    }


def _roster(frame: Snapshot) -> Roster:
    return replace(
        enumerate_roster(frame, CATALOGUE, route=DiscoveryRoute.BOOST),
        surface_variant=Surface.BOOST_PAGE,
        routes_taken=(SurfaceRoute.SHORTCUT,),
    )


def _checkin_entry(roster: Roster) -> Any:
    return next(candidate for candidate in roster.allowed_entries if candidate.key == CHECKIN)


class _WorldCapture:
    """Expose the world as a capture source while giving ``_context`` a first frame."""

    def __init__(self, world: _World, first: Snapshot) -> None:
        self.world = world
        self.frames = (first,)

    def capture(self) -> Snapshot:
        return self.world.capture()


def _world_context(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    recorded: dict[str, Snapshot],
    *,
    claimed_after_attempt: bool,
) -> tuple[RunContext, _World]:
    live = recorded['live']
    claimed = recorded['claimed']
    event = recorded['invite']
    coin = recorded['coin']
    task_go_taps = 0

    def on_tap(screen: str, label: str | None, _count: int) -> str | None:
        nonlocal task_go_taps
        if screen in {'boost_live', 'boost_claimed'} and label in {'go', 'g0', 'gd', 'od'}:
            task_go_taps += 1
            return 'destination'
        if screen == 'coins' and label == 'earn more':
            return 'boost_claimed' if claimed_after_attempt and task_go_taps > 0 else 'boost_live'
        return None

    world = _World(
        series={
            'boost_live': (live,),
            'boost_claimed': (claimed,),
            'coins': (coin,),
            'destination': (event,),
        },
        transitions={},
        start='boost_live',
        on_tap=on_tap,
    )
    roster = _roster(live)
    monkeypatch.setattr(engine, 'discover_roster', lambda *args, **kwargs: roster)
    context = _context(
        tmp_path,
        capture=cast(Any, _WorldCapture(world, live)),
        catalogue=CATALOGUE,
        corpus=CORPUS,
        clock=cast(Any, _SteppingClock()),
        budget=1000.0,
        max_tasks=4,
        start_normalisation=False,
    )
    context.capture = cast(Any, _WorldCapture(world, live))
    context.controller = Controller.from_frame(_RecordingDevice(world), live, rng=random.Random(0))
    context.navigate = world.navigate
    _seed_other_families(context, CATALOGUE, roster, keep={CHECKIN})
    return context, world


def test_the_recorded_invite_page_is_a_structural_event_destination(
    recorded: dict[str, Snapshot],
) -> None:
    event = recorded['invite']

    assert classify(event).state is ScreenState.PAGE
    assert classify_surface(event) is Surface.EVENT_PAGE
    assert SafetyGuard().inspect(event) is event
    assert classify_surface(recorded['live']) is Surface.BOOST_PAGE
    assert classify_surface(recorded['coin']) is Surface.ROWS_PRESENT


def test_the_event_marker_requires_a_title_above_the_invite_copy() -> None:
    copy = _box('Sorry, this event is currently invite-only.', 60, 500, 1100, 560)
    play = _box('Play more', 880, 1500, 1100, 1580)

    assert has_invite_event_markers(_snapshot(copy, play)) is False


def test_the_event_marker_requires_exactly_one_primary_control() -> None:
    title = _box('World Tour Go', 60, 200, 700, 300)
    copy = _box('Sorry, this event is currently invite-only.', 60, 500, 1100, 560)
    play = _box('Play more', 880, 1500, 1100, 1580)

    assert has_invite_event_markers(_snapshot(title, copy, play)) is True
    assert has_invite_event_markers(_snapshot(title, copy, play, _box('Play now', 60, 1600, 400, 1660))) is False


def test_the_event_marker_gives_a_task_surface_precedence(
    recorded: dict[str, Snapshot],
) -> None:
    boosted = replace(recorded['live'], boxes=(*recorded['live'].boxes, *recorded['invite'].boxes))

    assert has_invite_event_markers(boosted) is True
    assert classify_surface(boosted) is Surface.BOOST_PAGE


def test_the_recorded_event_then_a_claimed_sheet_settles_the_task_from_row_claimed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    recorded: dict[str, Snapshot],
) -> None:
    context, world = _world_context(tmp_path, monkeypatch, recorded, claimed_after_attempt=True)

    report = engine.run_once(context)

    task = next(task for task in report.tasks if task.key == CHECKIN)
    assert task.completed is True
    assert task.outcome == 'completed'
    assert task.verification == 'row_claimed'
    assert TITLE in task.detail
    assert 'claimed' in task.detail
    assert task.code is None

    snapshot = context.state.snapshot()
    assert snapshot.completions[CHECKIN] == 1
    assert CHECKIN not in snapshot.acted_unverified

    log = report.event_log_path.read_text(encoding='utf-8')
    assert '"event":"family_reconciled_from_sheet"' in log
    assert '"verification":"row_claimed"' in log
    assert '"code":"task_unverified"' not in log
    assert world.current == 'coins'
    assert world.navigations
    assert set(world.navigations) == {SurfaceRoute.SHORTCUT}
    summary = report.summary_path.read_text(encoding='utf-8')
    assert 'row_claimed' in summary
    assert TITLE in summary


def test_a_sheet_still_offering_a_live_go_keeps_the_task_failed_and_dispatchable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    recorded: dict[str, Snapshot],
) -> None:
    context, world = _world_context(tmp_path, monkeypatch, recorded, claimed_after_attempt=False)

    report = engine.run_once(context)

    task = next(task for task in report.tasks if task.key == CHECKIN)
    assert task.completed is False
    assert task.outcome == 'failed'
    assert task.verification != 'row_claimed'
    assert task.code is not None

    snapshot = context.state.snapshot()
    assert snapshot.completions.get(CHECKIN, 0) == 0
    assert CHECKIN in snapshot.acted_unverified

    entry = _checkin_entry(_roster(recorded['live']))
    assert entry.dispatch_target is not None
    assert entry.claimed is False
    assert world.current == 'coins'
    rotation = cast(dict[str, Any], cast(dict[str, Any], report.roster)['rotation'])
    assert CHECKIN in cast(list[str], rotation['offered_unclaimed_families'])
