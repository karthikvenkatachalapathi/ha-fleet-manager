"""Regression: common real-world breaking-change phrasings must block auto-update. Matching errs toward
manual review (a false positive costs a click; a false negative installs a breaking update unattended)."""
import pytest

from fleet_manager.services.automation import BREAKING_RE
from fleet_manager.services.release_parser import parse_breaking_sections

BREAKING = [
    'BREAKING: new auth flow replaces long-lived tokens',
    '### Breaking\n- The REST sensor no longer accepts a list',
    'Support for Python 3.11 is no longer supported. Upgrade your host first.',
    'Configs using the old yaml key will fail to start after this update.',
    'This release requires manual intervention before restart.',
    'Manual steps are needed to migrate your recorder database.',
    'This release drops support for the legacy API.',
    'Custom components must be updated to stay compatible.',
    'Action needed: re-authenticate the integration.',
    'Backwards-incompatible change to the websocket schema.',
    'Not backward compatible with 2025.x configurations.',
]
SAFE = [
    'Fixed a typo in the translation file.',
    'Improved performance of the history graph.',
    'Added a new camera entity for the doorbell.',
    'Thanks to everyone who contributed to this release!',
]


@pytest.mark.parametrize('text', BREAKING)
def test_breaking_phrasing_is_detected_by_the_auto_update_gate(text):
    assert BREAKING_RE.search(text), f'auto-update gate missed: {text!r}'


@pytest.mark.parametrize('text', BREAKING)
def test_breaking_phrasing_is_detected_by_the_section_parser(text):
    flagged, excerpt = parse_breaking_sections(text)
    assert flagged and excerpt, f'section parser missed: {text!r}'


@pytest.mark.parametrize('text', SAFE)
def test_ordinary_notes_do_not_block_auto_update(text):
    assert not BREAKING_RE.search(text), f'false positive: {text!r}'
    assert not parse_breaking_sections(text)[0], f'false positive: {text!r}'


@pytest.mark.parametrize('text', ['Breaking changes: x', 'action required: y', 'Deprecated: z', 'migration required', 'upgrade notes'])
def test_existing_phrases_still_match(text):
    assert BREAKING_RE.search(text) and parse_breaking_sections(text)[0]
