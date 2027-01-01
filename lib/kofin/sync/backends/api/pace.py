"""How much a listing asks of the server at once, taken from how it answers.

A page is sized to take about ``TARGET`` seconds, and pages are asked for
side by side only while that lists more items a second. Jellyfin finishes a
page whether or not anybody still waits for it, so one that went unanswered
is never asked for again as it was: the listing rests while the server is at
work on it, then asks for half, one page at a time.

Pure: no Kodi imports, and no clock or thread of its own.
"""

from collections import deque
from collections.abc import Callable, Iterator, Sequence
from typing import Any, NamedTuple, Optional

from kofin.core.http import DEFAULT_TIMEOUT, HttpError, TimedOut
from kofin.core.log import Logger

LOG = Logger(__name__)

# Seconds a page should take. A stop waits for the page in flight, and Kodi
# gives a script five seconds to end.
TARGET = 5.0
# Times the target a page may take before one page fewer is asked for at once.
SLOW = 2.0
# Pages in flight at most.
WIDEST = 3
# How much faster a listing has to get for one more page in flight to stay:
# pages that compete for the server cost it more for the same items.
PAYS = 1.1
# Rounds at a width before it is judged, by the better of them: the first at
# a new width has connections to open.
ROUNDS = 2
# Seconds to rest after a page went unanswered: as long as it was given.
REST = DEFAULT_TIMEOUT[1]
# A server that is busy without saying for how long: the first rest, doubled
# each time, and the longest.
BUSY_REST = 5.0
BUSY_MOST = 60.0
# Setbacks in a row that end the listing.
GIVE_UP = 4
# A proxy's word for a server that did not answer it in time, and its own or
# the server's for "not now".
OVERRUN_STATUSES = (504, 524)
BUSY_STATUSES = (429, 502, 503)


class Bounds(NamedTuple):
    """The items of a listing's first page, its smallest and its largest."""

    first: int
    least: int
    most: int


# A video's cost is nearly all per item, its cast above all, so a small page
# loses nothing. A song's page costs the server as much as a hundred songs
# before the first, so its pages stay larger.
VIDEO = Bounds(25, 5, 100)
MUSIC = Bounds(100, 50, 500)
# Ids named in one request. Each costs 35 characters of the request line,
# which Kestrel caps at 8 KiB by default and answers 414 past.
IDS = Bounds(50, 5, 50)


class Page(NamedTuple):
    start: int
    limit: int


class Answer(NamedTuple):
    page: Page
    body: Any
    # The items the page brought, and the listing's length where it says one.
    items: int
    total: Optional[int]
    error: Optional[Exception]
    began: float
    ended: float

    @property
    def took(self) -> float:
        return max(self.ended - self.began, 0.001)


# Starts a round of pages; what it returns waits for their answers.
Ask = Callable[[Sequence[Page]], Callable[[], list[Answer]]]


def overran(error: Optional[Exception]) -> bool:
    return isinstance(error, TimedOut) or (
        isinstance(error, HttpError) and error.status in OVERRUN_STATUSES
    )


def busy(error: Optional[Exception]) -> bool:
    return isinstance(error, HttpError) and error.status in BUSY_STATUSES


class Pace:
    """The size of the next page and the number of pages in flight, for the
    listings of one sort that follow one another."""

    def __init__(self, bounds: Bounds, widest: int = WIDEST) -> None:
        self.bounds = bounds
        self.widest = widest
        self.size = bounds.first
        self.width = 1
        # Items a second of the rounds at this width, and the best of the
        # width below while this one is on trial.
        self._rates: list[float] = []
        self._below: Optional[float] = None
        # A wider round that did not pay is not tried again.
        self._settled = False
        self._setbacks = 0
        self._pages = 0
        self._most = 1

    def begin(self) -> None:
        """Another listing. Its items cost the server something else, so the
        last one's rates are no measure of it."""
        if self._below is not None:
            self.width -= 1
        self._rates, self._below = [], None
        self._setbacks = self._pages = 0
        self._most = 1

    def cap(self, items: int) -> None:
        """The server hands out no page longer than ``items``."""
        self.bounds = Bounds(items, min(items, self.bounds.least), items)
        self.size = items

    def answered(self, answers: Sequence[Answer]) -> None:
        """A round came back whole."""
        self._setbacks = 0
        self._pages += len(answers)
        self._most = max(self._most, len(answers))
        slowest = max(answers, key=lambda answer: answer.took)
        # A listing's short last page says that the server is slow, and
        # never that it is quick.
        full = all(answer.items == self.size for answer in answers)
        before = self.size
        if full or slowest.took > TARGET:
            fit = int(slowest.items * TARGET / slowest.took)
            fit = max(before // 2, min(before * 2, fit))
            self.size = max(self.bounds.least, min(self.bounds.most, fit))
        if self.width > 1 and slowest.took > SLOW * TARGET:
            self._narrow(for_good=self._below is not None)
            return
        if not full or len(answers) < self.width:
            return
        seconds = max(a.ended for a in answers) - min(a.began for a in answers)
        self._rates.append(sum(a.items for a in answers) / max(seconds, 0.001))
        if len(self._rates) < ROUNDS:
            return
        rate = max(self._rates[-ROUNDS:])
        if self._below is not None and rate < PAYS * self._below:
            self._narrow(for_good=True)
            return
        self._below = None
        # Wider only once the size has found its place: a page that is still
        # growing lists faster for that alone.
        found = self.size < 1.5 * before or self.size == self.bounds.most
        if found and not self._settled and self.width < self.widest:
            self._rates, self._below = [], rate
            self.width += 1

    def _narrow(self, for_good: bool) -> None:
        self.width -= 1
        self._rates, self._below = [], None
        self._settled = self._settled or for_good

    def setback(self, failed: Sequence[Answer]) -> float:
        """Pages of a round went unanswered or were put off: one page at a
        time from here, and a smaller one where the server could not finish
        it. Returns the seconds to rest first, and raises the failure that
        is one too many in a row."""
        self._setbacks += 1
        rest = 0.0
        for answer in failed:
            assert answer.error is not None
            if self._setbacks >= GIVE_UP:
                raise answer.error
            if overran(answer.error):
                half = (answer.page.limit + 1) // 2
                self.size = max(self.bounds.least, min(self.size, half))
                rest = max(rest, REST)
                continue
            asked = getattr(answer.error, "retry_after", None)
            if asked is None:
                asked = BUSY_REST * 2 ** (self._setbacks - 1)
            rest = max(rest, min(asked, BUSY_MOST))
        self.width = 1
        self._rates, self._below, self._settled = [], None, True
        return rest

    def cut(self, page: Page) -> list[Page]:
        """A page to ask for again, in pages of the size it is now."""
        return [
            Page(at, min(self.size, page.start + page.limit - at))
            for at in range(page.start, page.start + page.limit, self.size)
        ]

    def __str__(self) -> str:
        return "%d page(s), at most %d at once, the last size %d" % (
            self._pages,
            self._most,
            self.size,
        )


def walk(
    ask: Ask,
    pace: Pace,
    pause: Callable[[float], bool],
    total: Optional[int] = None,
    start: int = 0,
) -> Iterator[Answer]:
    """Every page of a listing from ``start``, in its order, asked for as
    ``pace`` has it.

    A listing without a ``total`` has its first page asked for alone, whose
    answer says how long it is; one that brings fewer items than both the
    page and the listing hold is the most the server hands out at once.
    ``pause(seconds)`` waits, and answers True when the listing is to stop.

    The next round is asked for before the last one is handed over, so that
    the server works while its items are taken.
    """
    # Pages to ask for again, all of them ahead of ``cursor``.
    again: deque[Page] = deque()
    ready: dict[int, Answer] = {}
    cursor = handed = start

    def plan() -> list[Page]:
        nonlocal cursor
        if total is None:
            return [Page(start, pace.size)]
        pages: list[Page] = []
        while len(pages) < pace.width and (again or cursor < total):
            if again:
                pages.append(again.popleft())
                continue
            pages.append(Page(cursor, min(pace.size, total - cursor)))
            cursor += pages[-1].limit
        return pages

    def take() -> Iterator[Answer]:
        nonlocal handed
        while handed in ready:
            answer = ready.pop(handed)
            handed += answer.page.limit
            yield answer

    pace.begin()
    pages = plan()
    while pages:
        waiting = ask(pages)
        yield from take()
        answers = waiting()
        failed = [answer for answer in answers if answer.error is not None]
        for answer in failed:
            if answer.error and not (overran(answer.error) or busy(answer.error)):
                raise answer.error
        for answer in answers:
            if answer.error is None:
                ready[answer.page.start] = answer
        if failed:
            rest = pace.setback(failed)
            if total is not None:
                for answer in reversed(failed):
                    again.extendleft(reversed(pace.cut(answer.page)))
            LOG.debug(
                "the server could not keep up (%s): %d page(s) asked for again in "
                "%.0f s, %d items at a time",
                failed[0].error,
                len(failed),
                rest,
                pace.size,
            )
            yield from take()
            if pause(rest):
                raise InterruptedError("listing stopped")
        else:
            pace.answered(answers)
            if total is None:
                first = answers[0]
                total = first.total or 0
                cursor = start + first.page.limit
                if 0 < first.items < min(cursor, total) - start:
                    pace.cap(first.items)
                    cursor = start + first.items
                    ready[start] = first._replace(page=Page(start, first.items))
        pages = plan()
    yield from take()
