"""Issue #220 against the live 2026-12-04 earn-sheet frames.

The synthetic tests pin the rules; these two replay the reviewed captures the
run actually saw. The top frame carries both timed cards and the wrapped
``for you!`` tail; the scrolled frame still carries ``Daily quiz challenge``,
which has no duration and must remain an unrecognised, non-dispatchable row.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from PIL import Image

from aliexpress_coins.control.popups import load_popup_corpus
from aliexpress_coins.perception.geometry import DeviceGeometry
from aliexpress_coins.perception.ocr import RapidOcrEngine
from aliexpress_coins.perception.snapshot import Snapshot
from aliexpress_coins.runner import engine as runner_engine
from aliexpress_coins.tasks.catalogue import (
    TIMED_VISIT_MARGIN_SECONDS,
    TaskCatalogue,
    TaskCategory,
    load_task_catalogue,
)
from aliexpress_coins.tasks.discovery import DiscoveryRoute, enumerate_roster
from aliexpress_coins.tasks.surface import Surface, SurfaceRoute
from tests.test_runner_engine import _Capture, _coin_frame, _context, _seed_other_families, _surface

ROOT = Path(__file__).resolve().parents[1]
FLOWS = ROOT / 'tests' / 'data' / 'flows'
CATALOGUE_PATH = ROOT / 'specs' / 'tasks.yaml'
CAPTURED_AT = datetime(2026, 12, 4, 11, 52, tzinfo=UTC)
TOP = FLOWS / 'earn_more_coins_issue_220_sheet_top.png'
SCROLLED = FLOWS / 'earn_more_coins_issue_220_sheet_scrolled.png'


def _load(path: Path, engine: RapidOcrEngine) -> Snapshot:
    with Image.open(path) as opened:
        image = opened.convert('RGB')
    return Snapshot(
        image=image,
        boxes=engine.read(image),
        captured_at=CAPTURED_AT,
        geometry=DeviceGeometry.from_frame(image.width, image.height, density=240, sdk=35),
    )


@pytest.fixture(scope='module')
def engine() -> RapidOcrEngine:
    return RapidOcrEngine()


@pytest.fixture(scope='module')
def catalogue() -> TaskCatalogue:
    return load_task_catalogue(CATALOGUE_PATH)


def test_the_live_top_frame_infers_both_timed_cards_and_reconstructs_for_you(
    engine: RapidOcrEngine,
    catalogue: TaskCatalogue,
) -> None:
    roster = enumerate_roster(_load(TOP, engine), catalogue, route=DiscoveryRoute.BOOST)
    entries = {entry.title: entry for entry in roster.entries}

    browse = entries['Browse this page for 15s to earn']
    assert browse.allowed
    assert browse.category is TaskCategory.BROWSE_WAIT
    assert browse.inferred is True
    assert browse.spec is not None
    assert browse.spec.wait_seconds == 15 + TIMED_VISIT_MARGIN_SECONDS
    assert browse.progress_text == '0/3'
    assert browse.dispatchable

    coupons = entries['Coupons & shopping credits for you!']
    assert coupons.allowed
    assert coupons.inferred is True
    assert coupons.reconstructed is True
    assert coupons.label_fragments == ('Coupons & shopping credits', 'for you!')
    assert coupons.subtitle == 'Check out this page for 15 seconds'
    assert coupons.dispatchable
    assert browse.key != coupons.key
    assert browse.key is not None
    assert coupons.key is not None
    assert browse.key.startswith('timed_visit_')
    assert coupons.key.startswith('timed_visit_')

    assert roster.unrecognised_entries == ()


def test_the_live_scrolled_frame_keeps_daily_quiz_unknown(
    engine: RapidOcrEngine,
    catalogue: TaskCatalogue,
) -> None:
    roster = enumerate_roster(_load(SCROLLED, engine), catalogue, route=DiscoveryRoute.BOOST)
    quiz = next(entry for entry in roster.entries if entry.title == 'Daily quiz challenge')

    assert quiz.unrecognised
    assert quiz.denied
    assert quiz.rule is None
    assert quiz.reason == 'unrecognised'
    assert quiz.inferred is False
    assert quiz.dispatch_target is None
    assert quiz.subtitle == 'Unlock coins rewards as you play'
    assert quiz.action is not None
    assert quiz.action.text == 'OD'
    assert quiz.card_box is not None
    event = quiz.unrecognised_event
    assert event is not None
    assert event['label'] == 'Daily quiz challenge'
    assert event['action'] == 'OD'
    assert event['card_geometry'] is not None


def test_a_run_captures_the_live_unknown_card_end_to_end(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    engine: RapidOcrEngine,
    catalogue: TaskCatalogue,
) -> None:
    frame = _load(SCROLLED, engine)
    roster = enumerate_roster(frame, catalogue, route=DiscoveryRoute.BOOST)
    quiz = next(entry for entry in roster.entries if entry.title == 'Daily quiz challenge')
    roster = replace(
        roster,
        entries=(quiz,),
        surface_variant=Surface.BOOST_PAGE,
        routes_taken=(SurfaceRoute.SHORTCUT,),
    )
    _surface(monkeypatch, roster, frame)
    context = _context(
        tmp_path,
        capture=_Capture(frame, _coin_frame()),
        catalogue=catalogue,
        corpus=load_popup_corpus(ROOT / 'specs' / 'popups.yaml'),
        start_normalisation=False,
    )
    _seed_other_families(context, catalogue, roster)

    report = runner_engine.run_once(context)

    events = [
        json.loads(line) for line in report.event_log_path.read_text(encoding='utf-8').splitlines() if line.strip()
    ]
    unknown_events = [event for event in events if event.get('event') == 'unrecognised_task']
    assert len(unknown_events) == 1
    event = unknown_events[0]
    assert event['label'] == 'Daily quiz challenge'
    assert event['label_fragments'] == ['Daily quiz challenge']
    crop = report.run_dir / str(event['crop'])
    assert crop.is_file()
    payload = json.loads(report.json_path.read_text(encoding='utf-8'))
    assert payload['unknown_families'] == ['Daily quiz challenge']
    assert payload['unrecognised_tasks'][0]['crop'] == event['crop']
    assert '- **Unrecognised tasks:** Daily quiz challenge' in report.summary_path.read_text(encoding='utf-8')
