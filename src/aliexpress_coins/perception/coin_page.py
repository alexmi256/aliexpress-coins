"""Structural identity of the coin page, independent of rotating promo copy.

The page's wallet card was re-laid-out on 2026-12-04: the redeemable-credits
row (``Coins credits to redeem``) disappeared and ``Use coins, save more`` /
``100 coins ≈ C$1.46`` took its place. What survives is the page header, the
``Daily coins`` section and a wallet balance line. This module names that
structure so the surface classifier, the screen-state classifier and the task
executors share one definition instead of each spelling out a label list.

The old redeemable-credits layout is still accepted: a server-side rollout can
be staged per account, and the reviewed older frames carry the redeem row but
not a readable wallet balance. A bare number is never a balance on its own;
:func:`find_balance_number` only returns one when a ``worth C$…`` line sits just
below it on the same wallet row.
"""

from __future__ import annotations

import re
import unicodedata

from aliexpress_coins.perception.matching import (
    DEFAULT_MIN_OCR_SCORE,
    DEFAULT_MIN_SCORE,
    find_text,
    normalize,
)
from aliexpress_coins.perception.snapshot import Snapshot, TextBox

COIN_PAGE_HEADER = 'Coins'
"""The page header shared by every measured coin-page layout."""

COIN_PAGE_SECTION = 'Daily coins'
"""The stable section heading below the wallet card."""

COIN_PAGE_MARKERS = (COIN_PAGE_HEADER, COIN_PAGE_SECTION)
"""The structural pair that, with a balance line, identifies the coin page."""

COIN_PAGE_LEGACY_MARKERS: tuple[str, ...] = ('Coins credits to redeem',)
"""The pre-2026-12-04 wallet row, still accepted on the staged old layout."""

BOOST_MARKER = 'Coins boost'
"""The original boost-sheet header, whose top band can carry the wallet figure."""

BOOST_MARKER_CURRENT = 'Earn more coins'
"""The 2026-11-29 boost-sheet header, also accepted as a staged variant."""

BOOST_MARKERS: tuple[str, ...] = (BOOST_MARKER, BOOST_MARKER_CURRENT)
"""Every measured boost-sheet header accepted beside the coin page."""

PRODUCT_DETAIL_ITEM = re.compile(r'\bitem\s+\d+\s*/\s*\d+(?!\d)', re.IGNORECASE)
"""The product page's own item counter; a stable detail-page marker."""

PRODUCT_DETAIL_MARKERS = ('Add to cart', 'Buy now')
"""The purchase captions every measured surprise product page carries."""

BALANCE_TOP_FRACTION = 0.03
BALANCE_BOTTOM_FRACTION = 0.25
"""The measured wallet-card band, as fractions of the frame height."""

BALANCE_ANCHOR_MAX_GAP_FRACTION = 0.10
"""How far below the numeral the ``worth`` line may sit, as a frame fraction."""

_BARE_NUMBER = re.compile(r'^\s*(\d{1,3}(?:,\d{3})*|\d+)\s*$')
_WORTH_ANCHOR = re.compile(r'\bworth\s*(?:C\$|US\s*\$|CS|\$)\s*\d', re.IGNORECASE)


def _contains(snapshot: Snapshot, label: str) -> bool:
    """Find ``label`` the same way the task surface does, including OCR splits."""
    if find_text(snapshot, label, min_score=DEFAULT_MIN_SCORE, min_ocr_score=DEFAULT_MIN_OCR_SCORE) is not None:
        return True
    needle = normalize(label)
    return any(needle in normalize(box.text) for box in snapshot.boxes if box.score >= DEFAULT_MIN_OCR_SCORE)


def is_product_detail(snapshot: Snapshot) -> bool:
    """Whether the frame is the product page a surprise tile opens."""
    if any(
        box.score >= DEFAULT_MIN_OCR_SCORE and PRODUCT_DETAIL_ITEM.search(unicodedata.normalize('NFKC', box.text))
        for box in snapshot.boxes
    ):
        return True
    return all(_contains(snapshot, marker) for marker in PRODUCT_DETAIL_MARKERS)


def _has_exact_header(snapshot: Snapshot) -> bool:
    """Whether a box reads exactly ``Coins``, not the redeem row beneath it."""
    header = normalize(COIN_PAGE_HEADER)
    return any(box.score >= DEFAULT_MIN_OCR_SCORE and normalize(box.text) == header for box in snapshot.boxes)


def _worth_anchors(snapshot: Snapshot) -> tuple[TextBox, ...]:
    """Readable ``worth C$…`` boxes that can anchor a wallet balance."""
    return tuple(
        box
        for box in snapshot.boxes
        if box.score >= DEFAULT_MIN_OCR_SCORE and _WORTH_ANCHOR.search(unicodedata.normalize('NFKC', box.text))
    )


def _anchors_number(number: TextBox, anchors: tuple[TextBox, ...], *, frame_height: int) -> bool:
    """Whether one ``worth`` line belongs to ``number``'s wallet row."""
    left, _, right, bottom = number.bbox
    max_gap = frame_height * BALANCE_ANCHOR_MAX_GAP_FRACTION
    for anchor in anchors:
        anchor_left, anchor_top, anchor_right, _ = anchor.bbox
        gap = anchor_top - bottom
        if gap < 0 or gap > max_gap:
            continue
        if min(right, anchor_right) <= max(left, anchor_left):
            continue
        return True
    return False


def _find_anchored_balance_number(snapshot: Snapshot) -> float | None:
    """Read the anchored wallet numeral without asserting the surface identity."""
    anchors = _worth_anchors(snapshot)
    if not anchors:
        return None
    top = snapshot.height * BALANCE_TOP_FRACTION
    bottom = snapshot.height * BALANCE_BOTTOM_FRACTION
    for box in sorted(snapshot.boxes, key=lambda item: (item.bbox[1], item.bbox[0])):
        if box.score < DEFAULT_MIN_OCR_SCORE:
            continue
        if not top <= box.center[1] <= bottom:
            continue
        match = _BARE_NUMBER.match(box.text)
        if match is None:
            continue
        if _anchors_number(box, anchors, frame_height=snapshot.height):
            return float(match.group(1).replace(',', ''))
    return None


def has_coin_page_chrome(snapshot: Snapshot) -> bool:
    """Whether the page's own header and wallet row are plainly visible.

    This is the veto a bright content card needs: the 2026-12-04 coin page's
    ``Daily coins`` card fills the same rectangle as a dialog, so panel geometry
    alone is not overlay evidence while the ``Coins`` header and an anchored
    wallet balance are still on screen. A real modal dims or covers those
    pixels, so the veto does not disable genuine popup handling (issue #224).

    ``Daily coins`` is deliberately not required here. The card can rise above
    that heading as the page scrolls while the header and balance stay in
    place; requiring the section would let the false positive return on the
    next crop. The legacy redeemable-credits row is accepted for the staged
    pre-2026-12-04 layout, which has no anchored ``worth`` balance.
    """
    legacy = any(_contains(snapshot, marker) for marker in COIN_PAGE_LEGACY_MARKERS)
    if not (_has_exact_header(snapshot) or legacy):
        return False
    if legacy:
        return True
    return _find_anchored_balance_number(snapshot) is not None


def has_coin_page_structure(snapshot: Snapshot) -> bool:
    """Whether the frame carries the coin page's stable structure.

    The identity is the ``Coins`` header plus the ``Daily coins`` section plus
    either the wallet balance line or the legacy redeemable-credits row. The
    boost-sheet veto is applied by the surface layer, which owns that marker.
    """
    legacy = any(_contains(snapshot, marker) for marker in COIN_PAGE_LEGACY_MARKERS)
    if not (_has_exact_header(snapshot) or legacy) or not _contains(snapshot, COIN_PAGE_SECTION):
        return False
    if legacy:
        return True
    return _find_anchored_balance_number(snapshot) is not None


def find_balance_number(snapshot: Snapshot) -> float | None:
    """Read the wallet balance only on a proven coin page or boost sheet.

    The anchored numeral is not enough on its own: a product page or a feed can
    render a bare number above a ``worth C$…`` line too. The surface must also
    be the coin page's structure, or the boost sheet that keeps the wallet band
    visible over it.
    """
    if is_product_detail(snapshot):
        return None
    if not (has_coin_page_structure(snapshot) or any(_contains(snapshot, marker) for marker in BOOST_MARKERS)):
        return None
    return _find_anchored_balance_number(snapshot)


__all__ = [
    'BALANCE_ANCHOR_MAX_GAP_FRACTION',
    'BALANCE_BOTTOM_FRACTION',
    'BALANCE_TOP_FRACTION',
    'BOOST_MARKER',
    'BOOST_MARKERS',
    'BOOST_MARKER_CURRENT',
    'COIN_PAGE_HEADER',
    'COIN_PAGE_LEGACY_MARKERS',
    'COIN_PAGE_MARKERS',
    'COIN_PAGE_SECTION',
    'PRODUCT_DETAIL_ITEM',
    'PRODUCT_DETAIL_MARKERS',
    'find_balance_number',
    'has_coin_page_chrome',
    'has_coin_page_structure',
    'is_product_detail',
]
