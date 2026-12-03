"""Sanitized evidence for issue #204's widget-row measurement."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, cast

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
EVIDENCE = ROOT / 'tests' / 'data' / 'flows' / 'widget_issue_204_observation.json'
FIXTURES = ROOT / 'tests' / 'data' / 'flows'


def _payload() -> dict[str, Any]:
    document: object = json.loads(EVIDENCE.read_text(encoding='utf-8'))
    assert isinstance(document, dict)
    return cast(dict[str, Any], document)


def test_issue_204_records_the_measured_go_sheet_and_launcher_pin() -> None:
    payload = _payload()

    assert payload['issue'] == 204
    assert payload['device']['product'] == 'T3_US'
    assert payload['device']['captured_local_date'] == '2026-12-03'
    timeline = '\n'.join(item['what'] for item in payload['timeline'])
    assert 'Add widget & get +1' in timeline
    assert 'AddItemActivity' in timeline
    assert 'Add to home screen' in timeline
    assert 'balance still 260' in timeline
    assert 'launches AdcActivity' in timeline
    assert 'claimed check' in timeline


def test_issue_204_records_the_binding_and_the_clean_widget_set() -> None:
    payload = _payload()

    assert len(payload['dumpsys']['baseline_widgets']) == 2
    assert all('aliexpress' not in item.casefold() for item in payload['dumpsys']['baseline_widgets'])
    assert 'pkg:com.android.launcher3' in payload['dumpsys']['after_pin']
    assert 'AECoin2x2NormalWidget' in payload['dumpsys']['after_pin']
    assert any('deleteAppWidgetLocked()' in line for line in payload['dumpsys']['removal_log'])
    assert len(payload['dumpsys']['final_widgets']) == 2
    assert all('aliexpress' not in item.casefold() for item in payload['dumpsys']['final_widgets'])


def test_issue_204_answers_the_same_day_persistence_question() -> None:
    persistence = _payload()['persistence']

    assert 'survived removing the widget' in persistence['same_day']
    assert 'not measured' in persistence['next_day']


def test_issue_204_fixtures_match_their_recorded_hashes_and_geometry() -> None:
    payload = _payload()

    for name, fixture in payload['fixtures'].items():
        path = FIXTURES / name
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        assert digest == fixture['sha256'], name
        with Image.open(path) as image:
            assert image.size == (1200, 2000), name
            assert image.mode in {'RGB', 'P'}, name
