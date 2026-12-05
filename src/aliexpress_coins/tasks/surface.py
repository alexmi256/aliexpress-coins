"""Which task surface a frame shows, and which route produced it (issue #38).

The same ``AdcActivity`` renders different coin-page variants, and the task
rows are conditional. A runner that assumes rows are present waits on an empty
page and then reports an error; the honest answer is ``nothing available`` after
one warm re-entry. The variants therefore have names of their own, so #24/#25
can branch on what they need instead of treating every surprise as a failure.

Only text markers are used here. The red background on the boost page is a
style, not a marker (docs/07 §3), and there are no stored pixel constants.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence
from enum import StrEnum
from typing import Protocol
from uuid import uuid4

from aliexpress_coins.perception.coin_page import (
    BOOST_MARKER,
    BOOST_MARKER_CURRENT,
    BOOST_MARKERS,
    COIN_PAGE_HEADER,
    COIN_PAGE_LEGACY_MARKERS,
    COIN_PAGE_MARKERS,
    COIN_PAGE_SECTION,
    PRODUCT_DETAIL_ITEM,
    PRODUCT_DETAIL_MARKERS,
    has_coin_page_structure,
    is_product_detail,
)
from aliexpress_coins.perception.layout import (
    DEFAULT_ACTION_LABELS,
    Row,
    action_label_variants,
    find_action_in_row,
    find_progress_badge,
    group_rows,
)
from aliexpress_coins.perception.matching import (
    DEFAULT_MIN_OCR_SCORE,
    DEFAULT_MIN_SCORE,
    find_text,
    normalize,
    similarity,
)
from aliexpress_coins.perception.snapshot import Snapshot, TextBox
from aliexpress_coins.perception.state import TASK_TITLES, has_invite_event_markers, has_search_landing_markers

EMPTY_BOOST_MARKER = "There's nothing here yet"
"""The sentence the app renders when the boost list failed to populate."""

REDEEM_MARKER = 'YOU CAN NOW REDEEM!'
"""The post-task interstitial, which #24/#25 must exit rather than execute."""

SURPRISE_GRID_TITLE = 'Browse surprise items'
SURPRISE_GRID_SUBTITLE = 'Tap 3 items on this page'
"""The surprise grid's header and instruction (docs/07 §3)."""

SEARCH_LANDING_MARKER = 'Discover more'
"""The category-card section on the search landing (#108).

The landing also carries a search field and an account-specific
``Search history`` section. The history is never used as an identifier. The
heading alone is ordinary copy, so :func:`is_search_landing` also requires the
category grid's item-count lines below it.
"""

_SEARCH_RESULT_PRICE = re.compile(r'(?:C\$|US\s*\$|CS|\$)\s*\d', re.IGNORECASE)
_SEARCH_RESULT_SOLD = re.compile(r'\b\d[\d,.]*\s*sold\b', re.IGNORECASE)
_SEARCH_RESULT_FIELD_TEXT_TOP_FRACTION = 0.07
_SEARCH_RESULT_FIELD_TOP_FRACTION = 0.15
_SEARCH_RESULT_FIELD_LEFT_MIN_FRACTION = 0.18
_SEARCH_RESULT_FIELD_LEFT_MAX_FRACTION = 0.50
"""The query line starts inside this measured horizontal band of the field."""

_QUERY_CONFUSABLES = str.maketrans({'0': 'o', '1': 'l', '2': 'z', '5': 's', '8': 'b'})
"""Letter/digit shapes OCR confuses inside the submitted query field."""


def _fold_query_confusables(text: str) -> str:
    return text.translate(_QUERY_CONFUSABLES)


def _field_band_boxes(
    snapshot: Snapshot,
    *,
    top_fraction: float = _SEARCH_RESULT_FIELD_TEXT_TOP_FRACTION,
    bottom_fraction: float = _SEARCH_RESULT_FIELD_TOP_FRACTION,
) -> list[TextBox]:
    """Readable boxes in the search field band, ordered for reading."""
    top = snapshot.height * top_fraction
    bottom = snapshot.height * bottom_fraction
    boxes = [
        box
        for box in snapshot.boxes
        if box.score >= DEFAULT_MIN_OCR_SCORE and box.bbox[1] >= top and box.bbox[3] <= bottom and box.text.strip()
    ]
    boxes.sort(key=lambda box: (box.bbox[1], box.bbox[0]))
    return boxes


def _read_field_band(snapshot: Snapshot) -> str:
    """Join readable text in the search field band."""
    return ' '.join(box.text for box in _field_band_boxes(snapshot))


SEARCH_RESULTS_MARKERS = ('sold',)
"""The product-card copy shared by the measured results surface (#142)."""

SYSTEM_UI_TOP_FRACTION = 0.03
SYSTEM_UI_BOTTOM_FRACTION = 0.10
"""Frame-relative bands occupied by Android's status bar and taskbar."""

_CLOCK = re.compile(r'^\d{1,2}:\d{2}$')
_DAY = re.compile(r'^\d{1,2}$')
_REWARD_WORDS = frozenset({'coin', 'coins'})
_CLAIMED_ROW_WORDS = frozenset(
    {'check', 'checked', 'claimed', 'collected', 'completed', 'done', 'finished'},
)
_NON_TITLE_LABELS = frozenset(normalize(marker) for marker in BOOST_MARKERS)
"""Labels that identify the surface but can never name a task row."""
_WEEKDAYS = frozenset(
    {
        'mon',
        'monday',
        'tue',
        'tues',
        'tuesday',
        'wed',
        'weds',
        'wednesday',
        'thu',
        'thur',
        'thurs',
        'thursday',
        'fri',
        'friday',
        'sat',
        'saturday',
        'sun',
        'sunday',
        '一',
        '二',
        '三',
        '四',
        '五',
        '六',
        '日',
    }
)
"""Weekday spellings accepted in the measured clock/date widget.

The reference tablet's Canada/en launcher rendered the weekday as ``日`` in
issue #116, so the recogniser cannot assume an English locale.
"""

# ``COIN_PAGE_MARKERS`` is the stable structural pair (``Coins`` + ``Daily
# coins``), not a rotating promo row. The full identity also needs a wallet
# balance line or the staged old ``Coins credits to redeem`` row; see
# :func:`is_coin_page` and :mod:`aliexpress_coins.perception.coin_page`.

STREAK_MARKER = 'Daily coins'
"""The streak card's heading, which is also a roster task surface."""

INLINE_SUMMARY_MARKER = 'days streak'
"""The streak-days caption on the 2026-11-29 inline summary (issue #183).

The new coin page renders the ``Daily coins`` section as a four-row summary:
day chips, a ``7 days streak`` caption and four task lines. Its rows are an
*entry point* to the ``Earn more coins`` sheet, not the dispatchable list; the
measured run dispatched two summary rows and both executors failed because they
were not on a task surface.

An older coin page can also carry day chips and a ``Days streak`` caption, so
the caption alone is not the discriminator. :func:`is_inline_summary` requires
also that no catalogued task title has its own action; an old page with a real
``GO`` stays a dispatchable roster.
"""

STREAK_CONTROL_LABELS: tuple[str, ...] = ('Collect', 'Claim', 'Sign in')
"""The measured streak-card controls; ``GO`` belongs to the task rows below."""

STREAK_CARD_HEIGHT_RATIO = 5.0
"""How far below its heading the streak card may reach, in heading-row heights."""

COIN_STORE_MARKER = 'Use coins for discounts'
"""The header of the sponsored product list that ``Explore sponsored items`` opens.

``Applied`` and a price beside ``Disc:`` corroborate the page, but the header is
the stable marker: a variant with no discounted tile still carries it, while the
word ``discounts`` alone is too common in a feed. The page is a browse
destination with its own right-edge dwell chip, not an interstitial (#83).
"""

RECENTLY_VIEWED_MARKER = 'Recently viewed'
RECENTLY_VIEWED_SUBTITLE = 'Stack Coins, Save More!'
"""The header pair of the list ``Browse recently viewed items`` opens (#116).

The title alone is the header; the subtitle is stable copy on the measured
destination, so both are required before a frame is called the task surface.
That keeps an arbitrary product feed with a ``Recently viewed`` recommendation
strip from being accepted as the list (#218).
"""

HOME_FEED_MARKERS = ('New Shoppers', 'Bundle deals', 'Free items', 'Cordless Phone')
"""Headline copy on the app's own home/feed surface, measured on 2026-12-04/05.

The feed is not a task destination. A browse task that drifts back to it has lost
the page it was waiting on, even though the surface classifier cannot name the
feed as a known page variant (#218).
"""

HOME_NAV_TABS = frozenset({'home', 'shop', 'cart', 'account'})
"""Bottom-navigation labels that identify the app chrome on the home feed."""

SIGN_IN_MARKERS = ('Sign in', 'Log in', 'Sign in / Sign up', 'Log in / Sign up')
"""The wording a signed-out app shows instead of the account nickname.

Checked only when no coin/boost marker is present, because ``Sign in`` is also
a legitimate control label on the signed-in streak card. The measured signed-in
coin page never carries one of these prompts, so the absence of both page and
prompt stays ``UNKNOWN`` rather than becoming a false ``app_logged_out``.
"""

SHORTCUT_DEEP_LINK = 'aliexpress://goto?url=https%3A%2F%2Fm.aliexpress.com%2Fp%2Fcoin-index%2Findex.html'
"""The app's own coins route (docs/07 §1).

The flow layer fires this; this module only names it, because a task module
must not learn how to spawn adb. It is a *navigation* command, not a launch
command: the app has to be started and settled first.
"""

SHORTCUT_LAUNCH_DEEP_LINK = (
    'aliexpress://goto?url=https%3A%2F%2Fm.aliexpress.com%2Fp%2Fcoin-index%2Findex.html'
    '%3F_immersiveMode%3Dtrue%26from%3Dshortcut%26user_growth_type%3Dshortcut'
    '%26homescreen_src%3DcoinD11%26shortcutId%3DcoinsPromotion'
)
"""The intent a tap on the created ``Coins`` launcher shortcut sends (#158).

Measured 2026-11-26 from the pinned shortcut's persisted intent
(``/data/system_ce/0/shortcut_service/packages/com.alibaba.aliexpresshd.xml``):
the shortcut adds ``from=shortcut``, ``user_growth_type=shortcut``,
``homescreen_src=coinD11`` and ``shortcutId=coinsPromotion`` to the ordinary
coin-page URL. Firing the plain :data:`SHORTCUT_DEEP_LINK` after creation left
the balance unchanged in the #130 observation; this is the launcher's own
intent, not a home-screen coordinate.
"""

WIDGET_LAUNCH_DEEP_LINK = (
    'aliexpress://goto?url=https%3A%2F%2Fm.aliexpress.com%2Fp%2Fcoin-index%2Findex.html'
    '%3F_immersiveMode%3Dtrue%26adc_manifest%3Dcoinindex%26disableNav%3Dtrue'
    '%26from%3Dwidget%26aewidget_status%3DsignedAndHasWaitReceiveCoins'
    '%26bizId%3Dcoins%26widgetId%3Dwidget_coin_2x2_normal%26user_growth_scene%3Dwidget'
    '%26aewidget_biz_version%3D1%26aewidget_widgetId%3Dwidget_coin_2x2_normal'
    '%26aewidget_bizId%3Dcoins%26aewidget_login%3Dtrue%26aewidget_deviceLevel%3D1'
    '%26_launchTID%3D{launch_tid}%26wh_ttid%3Dadc'
)
"""The synthesised intent a tap on the ``AECoin2x2NormalWidget`` sends (#205).

Captured 2026-11-20 from the real widget during recon session 2 and recorded in
``tools/session_notes_to_issues.py:53-61``. The widget's ``dat`` URL adds
``from=widget``, ``user_growth_scene=widget`` and the ``aewidget_*`` markers to
the coin page; that server-visible signature selected a page variant with a
``Collect`` control and inline task rows, which a plain shortcut visit did not.

The captured ``dat`` already carries a per-launch ``_launchTID``. It is a format
placeholder here, not a literal uuid: :func:`widget_launch_deep_link` fills a
fresh value for every fire so a run's visit can be matched to what the server saw.
"""

SURFACE_REFRESH_LIMIT = 1
"""The number of warm re-entries a route may spend on an absent surface.

One is enough because the measured failure is a first-load race: a second
entry into the already-rendered process populates the list. More attempts do
not help — the roster is server-driven, so hammering the page changes nothing
and looks like automation.
"""


def widget_launch_deep_link(launch_tid: str | None = None) -> tuple[str, str]:
    """Render :data:`WIDGET_LAUNCH_DEEP_LINK` with a per-launch ``_launchTID``.

    Returns the URI and the id used in it. A caller may supply an id for a test
    or a replay; a live fire omits it and gets a fresh uuid.
    """
    tid = str(uuid4()) if launch_tid is None else launch_tid
    return WIDGET_LAUNCH_DEEP_LINK.format(launch_tid=tid), tid


class Surface(StrEnum):
    """The task-surface variant visible on arrival."""

    ROWS_PRESENT = 'rows_present'
    ROWS_ABSENT = 'rows_absent'
    INLINE_SUMMARY = 'inline_summary'
    BOOST_PAGE = 'boost_page'
    REDEEM_INTERSTITIAL = 'redeem_interstitial'
    EMPTY_BOOST = 'empty_boost'
    COIN_STORE = 'coin_store'
    SURPRISE_GRID = 'surprise_grid'
    SEARCH_LANDING = 'search_landing'
    SEARCH_RESULTS = 'search_results'
    PRODUCT_DETAIL = 'product_detail'
    EVENT_PAGE = 'event_page'
    NON_APP = 'non_app'
    UNKNOWN = 'unknown'


class SurfaceRoute(StrEnum):
    """An entry route that can produce the task surface.

    ``SHORTCUT`` is the default entry and the only recovery route: the measured
    recovery from an absent surface is a warm re-entry through it, and the retry
    budget is one re-entry, not two routes. ``WIDGET`` names the additive visit
    that :data:`WIDGET_LAUNCH_DEEP_LINK` requests once per run; it is fired by
    the run-scoped action, never selected as a recovery route.
    """

    SHORTCUT = 'shortcut'
    WIDGET = 'widget'


class RouteFirer(Protocol):
    """Fire one navigation route, without exposing how it is implemented."""

    def __call__(self, route: SurfaceRoute) -> None:
        """Navigate with ``route``; the app is expected to already be warm."""
        ...


def classify_surface(snapshot: Snapshot) -> Surface:
    """Name the page variant in ``snapshot``, or ``UNKNOWN`` when unsure.

    Precedence matters. A redeem interstitial is its own screen even if page
    markers remain visible underneath it. The empty boost page must be checked
    before the populated boost page because both carry the same header. A frame
    with no coin/boost marker is ``UNKNOWN`` rather than a guessed app page; the
    measured clock/date shape is the one ``NON_APP`` exception, so a wrong screen
    cannot silently become ``ROWS_ABSENT``.
    """
    if contains_text(snapshot, REDEEM_MARKER):
        return Surface.REDEEM_INTERSTITIAL

    if is_product_detail(snapshot):
        return Surface.PRODUCT_DETAIL

    if is_coin_store(snapshot):
        return Surface.COIN_STORE

    if is_event_page(snapshot):
        return Surface.EVENT_PAGE

    rows = has_task_rows(snapshot)

    if is_boost_page(snapshot):
        if is_empty_boost(snapshot):
            return Surface.EMPTY_BOOST
        if rows:
            return Surface.BOOST_PAGE
        return Surface.UNKNOWN

    if is_coin_page(snapshot):
        if is_inline_summary(snapshot):
            return Surface.INLINE_SUMMARY
        return Surface.ROWS_PRESENT if rows else Surface.ROWS_ABSENT

    if is_surprise_grid(snapshot):
        return Surface.SURPRISE_GRID

    if is_search_landing(snapshot):
        return Surface.SEARCH_LANDING

    if is_search_results(snapshot):
        return Surface.SEARCH_RESULTS

    if is_non_app_surface(snapshot):
        return Surface.NON_APP

    return Surface.UNKNOWN


def is_event_page(snapshot: Snapshot) -> bool:
    """Whether the frame is an invite-only event landing (#198).

    A task surface keeps precedence: the same words inside a boost row, product
    page, search/coin surface or coin page are copy, not the destination. The
    landing itself is identified structurally by
    :func:`~aliexpress_coins.perception.state.has_invite_event_markers`, so a
    renamed banner still matches and one literal string cannot classify a page.
    """
    if (
        is_boost_page(snapshot)
        or is_coin_page(snapshot)
        or is_product_detail(snapshot)
        or is_coin_store(snapshot)
        or is_surprise_grid(snapshot)
        or is_search_landing(snapshot)
        or is_search_results(snapshot)
        or contains_text(snapshot, REDEEM_MARKER)
    ):
        return False
    return has_invite_event_markers(snapshot)


def is_recently_viewed_list(snapshot: Snapshot) -> bool:
    """Whether the frame is the ``Recently viewed`` task destination (#116/#218).

    The list is identified by its own header and stable subtitle, and it is
    explicitly not a coin/boost/product surface. A feed card or a recommendation
    strip carrying the same words is not the destination: the measured list
    paints both labels above its product column.
    """
    if (
        is_boost_page(snapshot)
        or is_coin_page(snapshot)
        or is_coin_store(snapshot)
        or is_product_detail(snapshot)
        or contains_text(snapshot, REDEEM_MARKER)
    ):
        return False
    return contains_text(snapshot, RECENTLY_VIEWED_MARKER) and contains_text(snapshot, RECENTLY_VIEWED_SUBTITLE)


def is_home_feed(snapshot: Snapshot) -> bool:
    """Whether the frame is the app's own home/feed page, not a task destination.

    The 2026-12-04 home feed carried the fixed bottom navigation plus a
    ``New Shoppers`` / ``Bundle deals`` / ``Free items`` feed. Those are not task
    copy, and the same frame can paint an unrelated ``Ns`` product badge. This
    positive name lets a task wait stop on the foreign surface instead of polling
    its timer chip to the deadline (#218). A known task/app page keeps precedence
    so a destination that merely carries a nav band is not misnamed.
    """
    if (
        is_boost_page(snapshot)
        or is_coin_page(snapshot)
        or is_coin_store(snapshot)
        or is_product_detail(snapshot)
        or is_surprise_grid(snapshot)
        or is_search_landing(snapshot)
        or is_event_page(snapshot)
        or contains_text(snapshot, REDEEM_MARKER)
    ):
        return False
    labels = {normalize(box.text) for box in snapshot.boxes if box.score >= DEFAULT_MIN_OCR_SCORE and box.text.strip()}
    if not labels >= HOME_NAV_TABS:
        return False
    return any(contains_text(snapshot, marker) for marker in HOME_FEED_MARKERS) or contains_text(snapshot, 'AliExpress')


def is_non_app_surface(snapshot: Snapshot) -> bool:
    """Whether the frame is the measured launcher/clock surface, not an app page.

    Issue #116's post-tap frame contained only a status-bar clock, a small
    status glyph and the ``日`` / ``24`` date widget. That combination is evidence
    that AliExpress was not in the foreground; an ordinary unknown shopping page
    must not be recovered as though it were the launcher.

    The test is deliberately conservative: a clock in the status-bar band, a
    weekday/day pair in the content area, and no other readable content or known
    app marker. All bands are fractions of the frame, so no device pixels are
    stored. The date pair is also what keeps a loading skeleton or blank WebView
    (both carry a status-bar clock) out of this surface.
    """
    if (
        contains_text(snapshot, REDEEM_MARKER)
        or is_product_detail(snapshot)
        or is_coin_store(snapshot)
        or is_boost_page(snapshot)
        or is_coin_page(snapshot)
        or is_surprise_grid(snapshot)
        or is_search_landing(snapshot)
        or is_event_page(snapshot)
        or contains_text(snapshot, 'Coins quiz')
    ):
        return False

    content_top = snapshot.height * SYSTEM_UI_TOP_FRACTION
    content_bottom = snapshot.height * (1.0 - SYSTEM_UI_BOTTOM_FRACTION)
    readable = tuple(box for box in snapshot.boxes if box.score >= DEFAULT_MIN_OCR_SCORE and normalize(box.text))
    if not any(
        box.center[1] < content_top and _CLOCK.fullmatch(unicodedata.normalize('NFKC', box.text).strip())
        for box in readable
    ):
        return False

    content = tuple(box for box in readable if content_top <= box.center[1] <= content_bottom)
    if not content or not all(_is_system_widget_label(box.text) for box in content):
        return False
    return _has_date_widget(content)


def _is_system_widget_label(text: str) -> bool:
    """Whether a content label can belong to the clock/date widget only."""
    label = unicodedata.normalize('NFKC', text).strip()
    return _DAY.fullmatch(label) is not None or normalize(label) in _WEEKDAYS


def _has_date_widget(boxes: Sequence[TextBox]) -> bool:
    """Whether a weekday and day number share one widget line."""
    weekdays = tuple(box for box in boxes if normalize(box.text) in _WEEKDAYS)
    days = tuple(box for box in boxes if _DAY.fullmatch(unicodedata.normalize('NFKC', box.text).strip()))
    for weekday in weekdays:
        for day in days:
            tolerance = max(weekday.height, day.height)
            if abs(weekday.center[1] - day.center[1]) <= tolerance:
                return True
    return False


def is_boost_page(snapshot: Snapshot) -> bool:
    """Whether a measured boost sheet header is in the frame.

    Both ``Coins boost`` and the 2026-11-29 ``Earn more coins`` header are
    accepted so a staged rollout on either layout still opens the list (#183).
    """
    return any(contains_text(snapshot, marker) for marker in BOOST_MARKERS)


def is_inline_summary(snapshot: Snapshot) -> bool:
    """Whether the coin page is an entry-point summary rather than a roster.

    The 2026-11-29 summary carried an ``N days streak`` caption; the
    2026-12-04 layout dropped that caption and prints ``Day 11`` / ``Today``
    chips instead. Both print their task lines as copy with reward pills and no
    per-row action, so the caption is not the discriminator (issue #183, #215).

    The test is structural: an entry point is a coin page with a catalogued task
    title whose progress is unfinished and which carries no own action,
    regardless of which caption it prints. A page with a real ``GO`` row is a
    legitimate roster, and a page whose catalogued rows are all at-target or
    claimed is a claimed roster (a closed day), not an entry point.
    """
    if not is_coin_page(snapshot):
        return False
    return _has_unfinished_entry_point_row(snapshot)


def _has_unfinished_entry_point_row(snapshot: Snapshot) -> bool:
    """Whether an actionless, unfinished catalogued row makes this an entry point.

    The scan is two-pass so row order cannot hide work: any action-bearing titled
    row makes the frame a dispatchable roster, wherever it sits. Only when no row
    has an action does an unfinished catalogued row make the page an entry point.
    A row whose badge is at target or which carries a claimed marker is settled.
    """
    rows = group_rows(snapshot.boxes, snapshot.geometry)
    for row in rows:
        action = find_action_in_row(row)
        if action is not None and _row_has_readable_title(row, action):
            return False
    return any(_row_has_catalogued_title(row) and not _row_is_settled(row) for row in rows)


def _row_has_catalogued_title(row: Row) -> bool:
    """Whether ``row`` carries a catalogued title, tolerating split OCR.

    A wrapped title has no single box carrying the full label, so the row's text
    is also joined and matched the way the roster joins a split card. Individual
    boxes still use the matching layer's fuzzy threshold for OCR variants.
    """
    labels = [
        (box.text, normalize(box.text)) for box in row.boxes if box.score >= DEFAULT_MIN_OCR_SCORE and box.text.strip()
    ]
    joined = normalize(' '.join(text for text, _ in labels))
    for title in TASK_TITLES:
        needle = normalize(title)
        if any(
            label == needle or needle in label or similarity(title, label) >= DEFAULT_MIN_SCORE for _, label in labels
        ):
            return True
        if needle in joined or similarity(title, joined) >= DEFAULT_MIN_SCORE:
            return True
    return False


def _row_is_settled(row: Row) -> bool:
    """Whether the row's own badge is at target or it carries a claimed marker."""
    badge = find_progress_badge(row)
    if badge is not None and badge.complete and badge.box.score >= DEFAULT_MIN_OCR_SCORE:
        return True
    return any(box.score >= DEFAULT_MIN_OCR_SCORE and normalize(box.text) in _CLAIMED_ROW_WORDS for box in row.boxes)


def is_task_surface(snapshot: Snapshot) -> bool:
    """Whether a frame is a list the roster may be dispatched from.

    The old inline coin page and both boost sheet headers qualify. The new
    inline summary does not: it is an entry point whose rows were measured not
    to be task surfaces (#183).
    """
    if is_boost_page(snapshot):
        return True
    return is_coin_page(snapshot) and not is_inline_summary(snapshot)


def is_coin_store(snapshot: Snapshot) -> bool:
    """Whether the frame is the sponsored product list opened from the coin page."""
    return contains_text(snapshot, COIN_STORE_MARKER)


def is_surprise_grid(snapshot: Snapshot) -> bool:
    """Whether the frame is the surprise grid's header page.

    The boost row carries the same title and subtitle, so the row is explicitly
    excluded. The headerless, scrolled grid is recognised by the surprise
    executor and its guard, not by this global surface classifier.
    """
    return (
        not is_boost_page(snapshot)
        and contains_text(snapshot, SURPRISE_GRID_TITLE)
        and contains_text(snapshot, SURPRISE_GRID_SUBTITLE)
    )


def is_search_landing(snapshot: Snapshot) -> bool:
    """Whether the frame is the search landing opened by the search task.

    The boost row repeats the title ``Search for what you love``, so the boost
    page is explicitly excluded. ``Discover more`` is only ordinary copy by
    itself; the landing must also show the category grid's item-count lines.
    """
    return not is_boost_page(snapshot) and has_search_landing_markers(snapshot)


def is_search_results(snapshot: Snapshot, *, query: str | None = None) -> bool:
    """Whether the frame is the product results surface of a submitted search.

    The measured results page keeps the query in its field near the top and
    paints product cards with prices and ``N sold`` copy. When the executor
    knows the query it submitted, the query is matched as normalised text across
    the measured field band, with the matching layer's fuzzy threshold, so OCR
    may split ``wireless phone`` into two boxes or misspell it slightly. Without
    a query (the generic classifier used by the safety guard), a query-shaped
    line with at least two letters must start in the measured field position
    below the header/status bands, and the frame must show at least two product
    prices and two ``N sold`` lines. Landing, coin/boost, coin-store and
    product-detail frames are explicitly excluded.
    """
    if (
        is_search_landing(snapshot)
        or is_boost_page(snapshot)
        or is_coin_page(snapshot)
        or is_coin_store(snapshot)
        or is_product_detail(snapshot)
    ):
        return False

    prices = [
        box
        for box in snapshot.boxes
        if box.score >= DEFAULT_MIN_OCR_SCORE
        and _SEARCH_RESULT_PRICE.search(box.text)
        and box.bbox[1] > snapshot.height * SYSTEM_UI_TOP_FRACTION
        and box.bbox[3] < snapshot.height * (1.0 - SYSTEM_UI_BOTTOM_FRACTION)
    ]
    if not prices:
        return False

    if query is not None:
        field_text = normalize(_read_field_band(snapshot))
        query_text = normalize(query)
        if not query_text:
            return False
        folded_field = _fold_query_confusables(field_text)
        folded_query = _fold_query_confusables(query_text)
        if query_text in field_text or folded_query in folded_field:
            return True
        return max(similarity(query_text, field_text), similarity(folded_query, folded_field)) >= DEFAULT_MIN_SCORE

    field_boxes = _field_band_boxes(snapshot)
    field_left = snapshot.width * _SEARCH_RESULT_FIELD_LEFT_MIN_FRACTION
    field_right = snapshot.width * _SEARCH_RESULT_FIELD_LEFT_MAX_FRACTION
    field_text = normalize(' '.join(box.text for box in field_boxes))
    if not any(character.isalpha() for character in field_text):
        return False
    query_line = any(
        sum(character.isalpha() for character in box.text) >= 2 and field_left <= box.bbox[0] <= field_right
        for box in field_boxes
    )
    if not query_line:
        return False
    sold = [
        box for box in snapshot.boxes if box.score >= DEFAULT_MIN_OCR_SCORE and _SEARCH_RESULT_SOLD.search(box.text)
    ]
    return len(prices) >= 2 and len(sold) >= 2


def is_empty_boost(snapshot: Snapshot) -> bool:
    """Whether the frame is the boost page's empty state.

    The empty sentence is checked with a substring fallback because OCR often
    reads the whole call-to-action on one line.
    """
    return is_boost_page(snapshot) and contains_text(snapshot, EMPTY_BOOST_MARKER) and not has_task_rows(snapshot)


def has_task_rows(snapshot: Snapshot) -> bool:
    """Whether the frame shows at least one readable task row.

    A row is proven by a title, not merely by an action control. A bare ``GO``
    with a progress badge and no readable title is an unreadable row, not a task:
    accepting it is what let #137 report a completed night from a single
    title-less row. A known task title still counts on its own because the loaded
    boost page is measured by its header plus a task title, and a row can be
    captured before its control is legible.
    """
    for row in group_rows(snapshot.boxes, snapshot.geometry):
        action = find_action_in_row(row)
        if action is not None and _row_has_readable_title(row, action):
            return True
    return any(contains_text(snapshot, title) for title in TASK_TITLES)


def _row_has_readable_title(row: Row, action: TextBox) -> bool:
    """Whether ``row`` carries a label that can name the task it belongs to.

    The action itself, a progress badge, a reward and the surface header are
    never titles. This keeps a title-less ``GO`` row from confirming a list or a
    roster.
    """
    for box in row.boxes:
        if box is action or box.score < DEFAULT_MIN_OCR_SCORE:
            continue
        text = box.text.strip()
        if not text or not any(character.isalpha() for character in text):
            continue
        label = normalize(text)
        if label in _NON_TITLE_LABELS or label in _REWARD_WORDS:
            continue
        if any(
            similarity(action_label, text) >= DEFAULT_MIN_SCORE
            for action_label in action_label_variants(DEFAULT_ACTION_LABELS)
        ):
            continue
        return True
    return False


def contains_text(snapshot: Snapshot, label: str) -> bool:
    """Find ``label`` by fuzzy lookup, then by a normalised substring fallback."""
    if find_text(snapshot, label, min_score=DEFAULT_MIN_SCORE, min_ocr_score=DEFAULT_MIN_OCR_SCORE) is not None:
        return True
    needle = normalize(label)
    return any(needle in normalize(box.text) for box in snapshot.boxes if box.score >= DEFAULT_MIN_OCR_SCORE)


def is_logged_out(snapshot: Snapshot) -> bool:
    """Whether the frame is a signed-out surface, not a coin/task page.

    A sign-in prompt is ordinary on the home feed before the account is reached,
    so detection is deliberately conditional: the coin page and the boost page
    are both trusted signed-in surfaces, and only their absence plus a prompt is
    evidence. A frame with neither is ``UNKNOWN``, never an accusation.
    """
    if is_coin_page(snapshot) or is_boost_page(snapshot):
        return False
    return any(contains_text(snapshot, marker) for marker in SIGN_IN_MARKERS)


def is_coin_page(snapshot: Snapshot) -> bool:
    """Whether the frame is the coin page rather than a sheet or another page.

    The identity is structural: the ``Coins`` header, the ``Daily coins``
    section, and a wallet balance line (or the staged old redeemable-credits
    row). A boost sheet drawn over the page, a redeem interstitial and a product
    detail page keep their own vetoes, so a widened identity cannot dispatch
    from any of them.
    """
    return (
        has_coin_page_structure(snapshot)
        and not is_boost_page(snapshot)
        and not is_product_detail(snapshot)
        and not contains_text(snapshot, REDEEM_MARKER)
    )


__all__ = [
    'BOOST_MARKER',
    'BOOST_MARKERS',
    'BOOST_MARKER_CURRENT',
    'COIN_PAGE_HEADER',
    'COIN_PAGE_LEGACY_MARKERS',
    'COIN_PAGE_MARKERS',
    'COIN_PAGE_SECTION',
    'COIN_STORE_MARKER',
    'EMPTY_BOOST_MARKER',
    'HOME_FEED_MARKERS',
    'HOME_NAV_TABS',
    'INLINE_SUMMARY_MARKER',
    'PRODUCT_DETAIL_ITEM',
    'PRODUCT_DETAIL_MARKERS',
    'RECENTLY_VIEWED_MARKER',
    'RECENTLY_VIEWED_SUBTITLE',
    'REDEEM_MARKER',
    'SEARCH_LANDING_MARKER',
    'SHORTCUT_DEEP_LINK',
    'SHORTCUT_LAUNCH_DEEP_LINK',
    'SIGN_IN_MARKERS',
    'STREAK_CARD_HEIGHT_RATIO',
    'STREAK_CONTROL_LABELS',
    'STREAK_MARKER',
    'SURFACE_REFRESH_LIMIT',
    'SURPRISE_GRID_SUBTITLE',
    'SURPRISE_GRID_TITLE',
    'SYSTEM_UI_BOTTOM_FRACTION',
    'SYSTEM_UI_TOP_FRACTION',
    'WIDGET_LAUNCH_DEEP_LINK',
    'RouteFirer',
    'Surface',
    'SurfaceRoute',
    'classify_surface',
    'contains_text',
    'has_task_rows',
    'is_boost_page',
    'is_coin_page',
    'is_coin_store',
    'is_empty_boost',
    'is_event_page',
    'is_home_feed',
    'is_inline_summary',
    'is_logged_out',
    'is_non_app_surface',
    'is_product_detail',
    'is_recently_viewed_list',
    'is_search_landing',
    'is_search_results',
    'is_surprise_grid',
    'is_task_surface',
    'widget_launch_deep_link',
]
