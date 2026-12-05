"""Row and section layout inference over a frame's OCR boxes (issue #14).

Coordinates drift: a new task at the top of the boost list moves every row down,
so a remembered ``GO`` position is a tap on the wrong task. This module recovers
the rows from the current frame instead.

A row is a vertical cluster of boxes. The cluster tolerance is **derived from
the frame**: 2.25 times the median box height (capped at a fraction of the
frame height), never a stored pixel offset. The measured numbers that justify
the ratio are recorded in `docs/01-recon-findings.md` §7b and in issue #42, not
here. In short, 2.25 box heights covers the measured title-to-``GO`` gaps at
both the tablet and phone geometries (≈100 px and ≈68-70 px on 48 px and ≈43 px
text), while staying below the ~190 px gap between adjacent task rows and below
the 106 px gap that separates the coin-page card from its first task row.

Nearest-neighbour clustering can chain across a bridging box, so a cluster with
several action labels is split at the midpoints between those actions. A cluster
with one action is split around that action's vertical band: card copy above the
band cannot borrow the task row's button just because a bridging box joined the
two. That is what guarantees two task titles can never resolve to the same
button.

Rows are returned in reading order (top to bottom, boxes top-left first). A
row's action is the **rightmost** action label in its band, which is how a task
title becomes a tap target. Progress badges (``0/6``) attach to the same row;
section grouping turns the rows into what a human sees, for diagnostics.
"""

from __future__ import annotations

import re
import statistics
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from itertools import pairwise

from aliexpress_coins.perception.geometry import DeviceGeometry
from aliexpress_coins.perception.matching import (
    DEFAULT_MIN_OCR_SCORE,
    DEFAULT_MIN_SCORE,
    TextIndex,
    TextMatch,
    similarity,
)
from aliexpress_coins.perception.snapshot import TextBox

ROW_CENTER_TOLERANCE_HEIGHT_RATIO = 2.25
"""How far apart two box centres may be and still share a row.

Expressed as a multiple of the frame's median text-box height. Measured on the
committed boost and coin fixtures: median box heights are 48 px and 45 px; the
largest within-row centre gap is 86.5 px and the title-to-``GO`` gap is ≈100 px;
the coin-page card sits 106 px above its first task row and adjacent task rows
are ~190 px apart. A 3x tolerance merged the card into the first task row, which
is why the ratio is 2.25 rather than the 3x suggestion in the issue. That gives
108 px on the boost frame and 101 px on the coin frame: enough for both measured
within-row gaps, not enough to bridge the 106 px card gap. At 1080x1920 the
median is ≈43 px and the measured title-to-``GO`` gap is 68-70 px, so the same
rule covers the phone geometry with ≈97 px.
"""

MAX_ROW_TOLERANCE_FRAME_FRACTION = 0.1
"""A frame-relative cap on the derived tolerance.

One bad OCR box should not be able to turn the whole frame into one row.
"""

ROW_MAX_TEXT_SPAN_HEIGHT_RATIO = 1.6
"""How far a cluster without an action may span before it is split.

A header line is one text row; two stacked labels are further apart than this
fraction of the median height. Task rows are exempt because their action label
anchors the row instead.
"""

SECTION_HEADER_HEIGHT_RATIO = 1.25
"""A lone, text-bearing row this much taller than the median is a header."""

DEFAULT_ACTION_LABELS: tuple[str, ...] = ('GO',)
"""The action label measured on every task row."""

ACTION_OCR_VARIANTS: tuple[str, ...] = ('G0', 'GD', 'OD')
"""Other whole-box readings of ``GO`` produced by the pale-yellow button.

The 2026-11-29 sheet (#183) renders the control with a pale-yellow fill; on the
reference device RapidOCR read it as ``GD``/``OD`` with a confidence around
0.5-0.7, while the old red button read ``GO`` cleanly. The control is still the
same label and role, so the matching layer accepts these measured variants
rather than reintroducing a colour rule. Variants are full-label aliases: a
longer OCR line that merely contains ``GD`` is not an action.
"""


def action_label_variants(action_labels: Sequence[str] = DEFAULT_ACTION_LABELS) -> tuple[str, ...]:
    """Return each action label followed by its measured OCR variants."""
    variants: list[str] = []
    for label in action_labels:
        variants.append(label)
        if label.casefold() == 'go':
            variants.extend(ACTION_OCR_VARIANTS)
    return tuple(dict.fromkeys(variants))


_PROGRESS_PATTERN = re.compile(r'^\s*(?P<completed>\d+)\s*/\s*(?P<total>\d+)\s*$')


def _reading_key(box: TextBox) -> tuple[float, float, float, float]:
    """Top-to-bottom, then left-to-right, for a human reading the frame."""
    left, top, right, bottom = box.bbox
    return top, left, bottom, right


def _rightmost_key(box: TextBox) -> tuple[float, float]:
    """Order boxes by their right edge, then by centre, for action selection."""
    left, _, right, _ = box.bbox
    return right, (left + right) / 2.0


@dataclass(frozen=True, slots=True)
class Row:
    """One horizontal cluster of OCR boxes, in reading order."""

    boxes: tuple[TextBox, ...]

    def __post_init__(self) -> None:
        boxes = tuple(self.boxes)
        if not boxes:
            raise ValueError('a row needs at least one box')
        object.__setattr__(self, 'boxes', tuple(sorted(boxes, key=_reading_key)))

    @property
    def top(self) -> float:
        """The top edge of the row band."""
        return min(box.bbox[1] for box in self.boxes)

    @property
    def bottom(self) -> float:
        """The bottom edge of the row band."""
        return max(box.bbox[3] for box in self.boxes)

    @property
    def left(self) -> float:
        """The left edge of the row band."""
        return min(box.bbox[0] for box in self.boxes)

    @property
    def right(self) -> float:
        """The right edge of the row band."""
        return max(box.bbox[2] for box in self.boxes)

    @property
    def center_y(self) -> float:
        """The vertical centre of the row band."""
        return (self.top + self.bottom) / 2.0

    @property
    def height(self) -> float:
        """The height of the row band."""
        return self.bottom - self.top

    @property
    def text(self) -> str:
        """Every label in the row, joined for logs and reports."""
        return ' '.join(box.text for box in self.boxes)

    def action(
        self,
        action_labels: Sequence[str] = DEFAULT_ACTION_LABELS,
        *,
        min_score: float = DEFAULT_MIN_SCORE,
        min_ocr_score: float = DEFAULT_MIN_OCR_SCORE,
    ) -> TextBox | None:
        """The rightmost action label in this row, if there is one."""
        return find_action_in_row(
            self,
            action_labels,
            min_score=min_score,
            min_ocr_score=min_ocr_score,
        )

    @property
    def progress(self) -> ProgressBadge | None:
        """The progress badge that shares this row, if there is one."""
        return find_progress_badge(self)


@dataclass(frozen=True, slots=True)
class ProgressBadge:
    """A parsed ``completed/total`` badge and the box that carried it."""

    completed: int
    total: int
    box: TextBox

    def __post_init__(self) -> None:
        if self.completed < 0:
            raise ValueError('a progress badge cannot have a negative completed count')
        if self.total <= 0:
            raise ValueError('a progress badge total must be positive')
        if self.completed > self.total:
            raise ValueError('a progress badge completed count cannot exceed its total')

    @property
    def text(self) -> str:
        """The badge text exactly as OCR read it."""
        return self.box.text

    @property
    def fraction(self) -> float:
        """Completed units as a fraction of the total."""
        return self.completed / self.total

    @property
    def complete(self) -> bool:
        """Whether the badge reads as done."""
        return self.completed >= self.total


@dataclass(frozen=True, slots=True)
class Section:
    """A header and the rows beneath it, in reading order."""

    header: Row | None
    rows: tuple[Row, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, 'rows', tuple(self.rows))

    @property
    def title(self) -> str | None:
        """The header's text, or ``None`` for a leading headerless section."""
        return self.header.text if self.header is not None else None


def row_tolerance(boxes: Iterable[TextBox], geometry: DeviceGeometry) -> float:
    """Derive the vertical grouping tolerance from the frame itself.

    The median box height scales with the device, so the same rule survives the
    replay at 1080x1920. The frame-height cap only guards against a broken OCR
    result; it is a fraction, not a stored pixel value.
    """
    heights = tuple(box.height for box in boxes if box.height > 0)
    if not heights:
        return 0.0
    median_height = float(statistics.median(heights))
    derived = median_height * ROW_CENTER_TOLERANCE_HEIGHT_RATIO
    return min(derived, geometry.height * MAX_ROW_TOLERANCE_FRAME_FRACTION)


def _is_action_box(box: TextBox, action_labels: Sequence[str] = DEFAULT_ACTION_LABELS) -> bool:
    if box.score < DEFAULT_MIN_OCR_SCORE:
        return False
    return any(similarity(label, box.text) >= DEFAULT_MIN_SCORE for label in action_label_variants(action_labels))


def action_boxes(
    boxes: Iterable[TextBox],
    geometry: DeviceGeometry,
    *,
    action_labels: Sequence[str] = DEFAULT_ACTION_LABELS,
) -> tuple[TextBox, ...]:
    """The distinct visible action controls, independently of row grouping.

    Repeated OCR detections of one button collapse within the same derived
    vertical band. This deliberately does not call :func:`group_rows`: it is the
    sanity check that notices when the splitter failed to enumerate a row, and
    it now also names each control a binding pass must account for.
    """
    ordered = tuple(boxes)
    actions = tuple(box for box in ordered if _is_action_box(box, action_labels))
    if not actions:
        return ()
    band = row_tolerance(ordered, geometry)
    return _distinct_actions(tuple(sorted(actions, key=lambda box: (box.center[1], box.bbox[0]))), band)


def count_action_boxes(
    boxes: Iterable[TextBox],
    geometry: DeviceGeometry,
    *,
    action_labels: Sequence[str] = DEFAULT_ACTION_LABELS,
) -> int:
    """Count visible action controls independently of row grouping."""
    return len(action_boxes(boxes, geometry, action_labels=action_labels))


def _distinct_actions(actions: tuple[TextBox, ...], band: float) -> tuple[TextBox, ...]:
    """Keep one action per vertical band, discarding duplicate OCR detections."""
    distinct: list[TextBox] = []
    for action in actions:
        if not distinct or action.center[1] - distinct[-1].center[1] > band:
            distinct.append(action)
    return tuple(distinct)


def _split_at_actions(cluster: tuple[TextBox, ...], actions: tuple[TextBox, ...]) -> tuple[tuple[TextBox, ...], ...]:
    """Split a chained cluster at the midpoints between its action labels."""
    boundaries = [(earlier.center[1] + later.center[1]) / 2.0 for earlier, later in pairwise(actions)]
    groups: list[tuple[TextBox, ...]] = []
    current: list[TextBox] = []
    boundary = 0
    for box in cluster:
        while boundary < len(boundaries) and box.center[1] > boundaries[boundary]:
            groups.append(tuple(current))
            current = []
            boundary += 1
        current.append(box)
    groups.append(tuple(current))
    return tuple(groups)


def _split_at_largest_gap(cluster: tuple[TextBox, ...], limit: float) -> tuple[tuple[TextBox, ...], ...]:
    """Recursively split a long text cluster at its widest internal gap."""
    if len(cluster) < 2 or cluster[-1].center[1] - cluster[0].center[1] <= limit:
        return (cluster,)

    widest = max(
        range(len(cluster) - 1),
        key=lambda index: cluster[index + 1].center[1] - cluster[index].center[1],
    )
    left = _split_at_largest_gap(cluster[: widest + 1], limit)
    right = _split_at_largest_gap(cluster[widest + 1 :], limit)
    return left + right


def _split_cluster(
    cluster: tuple[TextBox, ...],
    median_height: float,
    tolerance: float,
) -> tuple[tuple[TextBox, ...], ...]:
    actions = _distinct_actions(tuple(box for box in cluster if _is_action_box(box)), median_height)
    if len(actions) >= 2:
        return _split_at_actions(cluster, actions)
    if len(actions) == 1 and tolerance > 0:
        return _split_around_action(cluster, actions[0], tolerance, median_height)
    return _split_text_cluster(cluster, median_height)


def _split_around_action(
    cluster: tuple[TextBox, ...],
    action: TextBox,
    tolerance: float,
    median_height: float,
) -> tuple[tuple[TextBox, ...], ...]:
    """Keep only the action's own vertical band in an action-bearing row.

    The measured coin-page card and its first task row can chain into one
    cluster even though the task title and ``GO`` are close together and the
    card's last line is already too far above the button. Splitting at the
    button, rather than lowering the global tolerance, preserves every measured
    title-to-``GO`` gap while returning the card copy as separate text rows.
    """
    anchor = action.center[1]
    anchored = tuple(box for box in cluster if abs(box.center[1] - anchor) <= tolerance)
    before = tuple(box for box in cluster if box.center[1] < anchor - tolerance)
    after = tuple(box for box in cluster if box.center[1] > anchor + tolerance)
    parts = _split_text_cluster(before, median_height) if before else ()
    return (*parts, anchored, *(_split_text_cluster(after, median_height) if after else ()))


def _split_text_cluster(cluster: tuple[TextBox, ...], median_height: float) -> tuple[tuple[TextBox, ...], ...]:
    if len(cluster) < 2 or median_height <= 0:
        return (cluster,)
    limit = median_height * ROW_MAX_TEXT_SPAN_HEIGHT_RATIO
    if cluster[-1].center[1] - cluster[0].center[1] > limit:
        return _split_at_largest_gap(cluster, limit)
    return (cluster,)


def group_row_clusters(boxes: Iterable[TextBox], geometry: DeviceGeometry) -> tuple[tuple[TextBox, ...], ...]:
    """The raw nearest-neighbour clusters before any action-aware split.

    :func:`group_rows` returns the task rows after splitting a chained cluster
    around its action control. Diagnostics need the cluster *as it chained*, so
    they can prove a card or a shortcut strip was joined to a neighbouring row
    before the splitter repaired it. The tolerance is the same derived one used
    by :func:`group_rows`; there are no stored pixel gaps.
    """
    ordered = sorted(boxes, key=lambda box: (box.center[1], box.bbox[0], box.bbox[1]))
    if not ordered:
        return ()

    tolerance = row_tolerance(ordered, geometry)
    clusters: list[tuple[TextBox, ...]] = []
    current: list[TextBox] = [ordered[0]]
    for box in ordered[1:]:
        if box.center[1] - current[-1].center[1] <= tolerance:
            current.append(box)
        else:
            clusters.append(tuple(current))
            current = [box]
    clusters.append(tuple(current))
    return tuple(clusters)


def group_rows(boxes: Iterable[TextBox], geometry: DeviceGeometry) -> tuple[Row, ...]:
    """Cluster boxes into rows by vertical band, in reading order.

    Boxes are visited by their vertical centres. A box joins the current row
    while its centre is within :func:`row_tolerance` of the previous box; the
    first larger gap starts a new row. The tolerance comes from the frame, so a
    row moves without changing the pairing inside it.

    A cluster that still contains more than one action label is split at the
    midpoints between those actions, because nearest-neighbour clustering can
    otherwise chain through a bridging box and make two tasks share a button.
    A cluster with one action is split around that action's derived vertical
    band, so copy above the band cannot borrow its button. These splits use
    :data:`DEFAULT_ACTION_LABELS`; a surface with different row controls must
    extend that set to get the same guarantees. A cluster without an action is
    split at its widest text gap when it spans more than one stacked line.
    """
    ordered = sorted(boxes, key=lambda box: (box.center[1], box.bbox[0], box.bbox[1]))
    if not ordered:
        return ()

    heights = tuple(box.height for box in ordered if box.height > 0)
    median_height = float(statistics.median(heights)) if heights else 0.0
    tolerance = row_tolerance(ordered, geometry)

    rows: list[Row] = []
    for cluster in group_row_clusters(ordered, geometry):
        rows.extend(Row(part) for part in _split_cluster(cluster, median_height, tolerance))
    return tuple(rows)


def row_of(rows: Iterable[Row], target: TextBox | TextMatch) -> Row | None:
    """Return the row that contains ``target``, or ``None``.

    ``target`` may be a raw :class:`TextBox` or a :class:`TextMatch` from the
    matching layer, so a task title that was just found can be turned into its
    row without a second lookup.
    """
    wanted = target.box if isinstance(target, TextMatch) else target
    for row in rows:
        if any(box is wanted or box == wanted for box in row.boxes):
            return row
    return None


def find_action_in_row(
    row: Row,
    action_labels: Sequence[str] = DEFAULT_ACTION_LABELS,
    *,
    min_score: float = DEFAULT_MIN_SCORE,
    min_ocr_score: float = DEFAULT_MIN_OCR_SCORE,
) -> TextBox | None:
    """Return the rightmost action label inside a row's band.

    A task title is on the left and its button is the rightmost matching label,
    so selecting by position rather than by remembering coordinates is what
    keeps the pairing stable when a new task shifts the list.
    """
    labels = action_label_variants(action_labels)
    if not labels:
        return None

    index = TextIndex(row.boxes)
    best: TextBox | None = None
    for label in labels:
        for match in index.find_all(label, min_score=min_score, min_ocr_score=min_ocr_score):
            if best is None or _rightmost_key(match.box) > _rightmost_key(best):
                best = match.box
    return best


def parse_progress_badge(text: str) -> tuple[int, int] | None:
    """Parse a ``completed/total`` badge, or return ``None``.

    Spaces around the slash are tolerated because OCR sometimes inserts them;
    anything else in the string (a currency amount, a reward, a date) is not a
    badge. A zero total is rejected rather than producing a division by zero.
    """
    normalised = unicodedata.normalize('NFKC', text)
    match = _PROGRESS_PATTERN.match(normalised)
    if match is None:
        return None
    completed = int(match.group('completed'))
    total = int(match.group('total'))
    if total <= 0 or completed > total:
        return None
    return completed, total


def find_progress_badge(row: Row) -> ProgressBadge | None:
    """Return the rightmost progress badge in ``row``, if any."""
    best: ProgressBadge | None = None
    for box in row.boxes:
        parsed = parse_progress_badge(box.text)
        if parsed is None:
            continue
        completed, total = parsed
        badge = ProgressBadge(completed=completed, total=total, box=box)
        if best is None or _rightmost_key(box) > _rightmost_key(best.box):
            best = badge
    return best


def is_section_header(
    row: Row,
    *,
    median_box_height: float,
    header_labels: Sequence[str] = (),
    min_score: float = DEFAULT_MIN_SCORE,
    header_height_ratio: float = SECTION_HEADER_HEIGHT_RATIO,
) -> bool:
    """Whether ``row`` visually or textually starts a section.

    A known label wins. Otherwise a header is a lone, text-bearing row that is
    visibly taller than the frame's median text box; numeric-only rows such as
    a balance are not headers.
    """
    labels = tuple(header_labels)
    if any(similarity(label, box.text) >= min_score for label in labels for box in row.boxes):
        return True
    if median_box_height <= 0 or len(row.boxes) != 1:
        return False
    text = row.boxes[0].text
    if not any(character.isalpha() for character in text):
        return False
    return row.height >= median_box_height * header_height_ratio


def group_sections(
    rows: Iterable[Row],
    *,
    header_labels: Sequence[str] = (),
    min_score: float = DEFAULT_MIN_SCORE,
    header_height_ratio: float = SECTION_HEADER_HEIGHT_RATIO,
) -> tuple[Section, ...]:
    """Group rows under their headers, in reading order.

    ``header_labels`` names headers the caller already knows (``Coins boost``);
    when it is empty, a lone prominent text row is treated as a header. Rows
    before the first header form a headerless section, so no row is dropped.
    """
    ordered = tuple(rows)
    if not ordered:
        return ()

    heights = tuple(box.height for row in ordered for box in row.boxes if box.height > 0)
    median_height = float(statistics.median(heights)) if heights else 0.0
    labels = tuple(header_labels)

    sections: list[Section] = []
    header: Row | None = None
    body: list[Row] = []
    for row in ordered:
        if is_section_header(
            row,
            median_box_height=median_height,
            header_labels=labels,
            min_score=min_score,
            header_height_ratio=header_height_ratio,
        ):
            if header is not None or body:
                sections.append(Section(header=header, rows=tuple(body)))
            header = row
            body = []
        else:
            body.append(row)
    sections.append(Section(header=header, rows=tuple(body)))
    return tuple(sections)
