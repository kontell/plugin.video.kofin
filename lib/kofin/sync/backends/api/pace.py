"""How much a listing asks of the server at once, taken from how it answers.

A page is sized to take about ``TARGET`` seconds, and pages are asked for
side by side only while that lists more items a second. Jellyfin finishes a
page whether or not anybody still waits for it, so after one that went
unanswered the listing rests while the server is at work on it, then asks for
half, down to the smallest page, one at a time.

Pure: no Kodi imports, and no clock or thread of its own.
"""

from collections import deque
from collections.abc import Callable, Iterator, Sequence
from typing import Any, NamedTuple, Optional, Protocol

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
# Pages asked for or waiting behind one that has not answered, for each in
# flight. They wait as they came, rows and all, and a page that hangs would
# have the whole listing do so.
AHEAD = 2
# Pages asked for after a slow one and answered before it that show it hung by
# itself, on a connection that stalled say. A slow server keeps them all.
OVERTAKEN = 2
# How much faster a listing has to get for one more page in flight to stay:
# pages that compete for the server cost it more for the same items.
PAYS = 1.1
# Answers, for each page in flight, before their number is judged.
ROUNDS = 2
# And before one that paid has to show it again, twice as many each time it
# does. A server that was busy or only starting when a width was tried lists
# faster later for that alone.
AGAIN = 8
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


class Pages(Protocol):
    """Where a listing's pages come from."""

    def ask(self, page: Page) -> None:
        """Ask for a page, beside those still in flight."""

    def answer(self) -> Answer:
        """Wait for one of the pages in flight, whichever is first."""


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
        # The most items a page has brought.
        self.brought = 0
        # The pages asked for at this width, which began no sooner than
        # ``_since``: how many have answered, and the items and the seconds
        # of the last of them. Never the answers, which hold a page's rows.
        self._shown = 0
        self._last: deque[tuple[int, float]] = deque()
        self._since = 0.0
        # When the pages asked for last, of those that answered, were asked
        # for.
        self._begun: list[float] = []
        # The items a second of the width below while this one is on trial.
        self._below: Optional[float] = None
        self._again = AGAIN
        self._setbacks = 0
        self._pages = 0
        self._most = 1

    def begin(self) -> None:
        """Another listing. Its items cost the server something else, so the
        last one's rates are no measure of it."""
        if self._below is not None:
            self.width -= 1
        self._start_over(0.0)
        self._setbacks = self._pages = 0
        self._most = 1

    def cap(self, items: int) -> None:
        """The server hands out no page longer than ``items``."""
        self.bounds = Bounds(items, min(items, self.bounds.least), items)
        self.size = items

    def asked(self, flying: int) -> None:
        """``flying`` pages are in flight."""
        self._most = max(self._most, flying)

    def answered(self, answer: Answer) -> None:
        """A page came back."""
        self._setbacks = 0
        self._pages += 1
        self.brought = max(self.brought, answer.items)
        overtaken = len(self._begun) == OVERTAKEN and answer.began < self._begun[0]
        self._begun = sorted([*self._begun, answer.began])[-OVERTAKEN:]
        if overtaken and answer.took > SLOW * TARGET:
            return
        self._fit(answer)
        if answer.began < self._since:
            return  # asked for beside another number of pages
        if self.width > 1 and answer.took > SLOW * TARGET:
            self._turn(self.width - 1, answer, for_good=self._below is not None)
            return
        page = answer.page
        if answer.total is not None and page.start + page.limit >= answer.total:
            return  # the last one is short, and lists slowly for that alone
        self._shown += 1
        self._last.append((answer.items, answer.took))
        if self._shown < ROUNDS * self.width:
            return
        while len(self._last) > ROUNDS * self.width:
            self._last.popleft()
        # Every page in flight lists its items in the time it takes.
        items, seconds = map(sum, zip(*self._last))
        rate = self.width * items / seconds
        if self._below is not None and rate < PAYS * self._below:
            self._turn(self.width - 1, answer, for_good=True)
            return
        if self._below is None and self._shown >= self._again * self.width:
            if self.width > 1:
                self._again *= 2
                self._turn(self.width - 1, answer)
                return
        self._below = None
        # Wider only once the size has found its place: a page that is still
        # growing lists faster for that alone.
        found = self.size < 1.5 * page.limit or self.size == self.bounds.most
        if found and self.width < self.widest:
            self._turn(self.width + 1, answer)
            self._below = rate

    def _fit(self, answer: Answer) -> None:
        """The size that would have taken ``TARGET``, a doubling or a halving
        away at most."""
        if answer.items >= self.size:
            low, high = answer.items // 2, answer.items * 2
        elif answer.took > TARGET:
            # Fewer items than a page holds now, a listing's last ones say,
            # tell that the server is slow, and never that it is quick.
            low, high = self.size // 2, self.size
        else:
            return
        fit = max(low, min(high, int(answer.items * TARGET / answer.took)))
        self.size = max(self.bounds.least, min(self.bounds.most, fit))

    def _turn(self, width: int, answer: Answer, for_good: bool = False) -> None:
        """Another number of pages in flight from ``answer`` on; ``for_good``
        where more of them did not pay, which are not tried again."""
        self.width = width
        self._start_over(answer.ended)
        if for_good:
            self.widest, self._again = width, AGAIN

    def _start_over(self, since: float) -> None:
        self._shown, self._since, self._below = 0, since, None
        self._last.clear()

    def setback(self, failed: Sequence[Answer]) -> float:
        """Pages went unanswered or were put off: one page at a time from
        here, and a smaller one where the server could not finish it. Returns
        the seconds to rest first, and raises the failure that is one too
        many in a row."""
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
        self.width = self.widest = 1
        self._start_over(self._since)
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
    pages: Pages,
    pace: Pace,
    pause: Callable[[float], bool],
    total: Optional[int] = None,
    start: int = 0,
) -> Iterator[Answer]:
    """Every page of a listing from ``start``, in its order, asked for as
    ``pace`` has it.

    A listing without a ``total`` has its first page asked for alone, whose
    answer says how long it is. Where a page brings fewer items than both it
    and the listing hold, and no page brought more, that is the most the
    server hands out at once: the rest is asked for again, and no page is
    longer from there. After a longer one it is a page cut short, which the
    caller has to refuse. ``pause(seconds)`` waits, and answers True when the
    listing is to stop.

    A page is asked for as soon as any other has answered, before that one
    is handed over, so that the server works while its items are taken. Behind
    one that has not answered there are no more than ``AHEAD`` has it.
    """
    # Pages to ask for again, in their order and all of them ahead of
    # ``cursor``.
    again: list[Page] = []
    # Pages that answered before one ahead of them in the listing.
    ready: dict[int, Answer] = {}
    cursor = handed = start
    flying = 0

    def following() -> Optional[Page]:
        nonlocal cursor
        if total is None:
            return None if flying else Page(start, pace.size)
        # The first page that has not answered, and how many wait behind it.
        gap, behind = handed, len(ready)
        while gap in ready:
            gap += ready[gap].page.limit
            behind -= 1
        full = flying + behind >= AHEAD * pace.width
        # That page is asked for again however many wait for it.
        if again and (not full or again[0].start == gap):
            return again.pop(0)
        if full or cursor >= total:
            return None
        page = Page(cursor, min(pace.size, total - cursor))
        cursor += page.limit
        return page

    def capped(answer: Answer) -> Answer:
        nonlocal cursor
        start, limit = answer.page
        held = min(limit, (answer.total or 0) - start)
        if not max(1, pace.brought) <= answer.items < held:
            return answer
        pace.cap(answer.items)
        if cursor == start + limit:
            cursor = start + answer.items
        else:
            rest = Page(start + answer.items, held - answer.items)
            again.extend(pace.cut(rest))
            again.sort()
        return answer._replace(page=Page(start, answer.items))

    def take() -> Iterator[Answer]:
        nonlocal handed
        while handed in ready:
            answer = ready.pop(handed)
            handed += answer.page.limit
            yield answer

    pace.begin()
    while True:
        while flying < pace.width:
            page = following()
            if page is None:
                break
            pages.ask(page)
            flying += 1
            pace.asked(flying)
        yield from take()
        if not flying:
            return
        answer = pages.answer()
        flying -= 1
        if answer.error is None:
            if total is None:
                total = answer.total or 0
                cursor = start + answer.page.limit
            answer = capped(answer)
            ready[answer.page.start] = answer
            pace.answered(answer)
            continue
        # The server is at work on the others too: nothing more is asked of it
        # before they have answered.
        answers = [answer, *(pages.answer() for _ in range(flying))]
        flying = 0
        failed, fatal = [], None
        for answer in answers:
            if answer.error is None:
                answer = capped(answer)
                ready[answer.page.start] = answer
            elif overran(answer.error) or busy(answer.error):
                failed.append(answer)
            else:
                fatal = fatal or answer.error
        if fatal is not None:
            # A listing is gone on with from the last of what it was given.
            yield from take()
            raise fatal
        rest = pace.setback(failed)
        if total is not None:
            for answer in failed:
                again.extend(pace.cut(answer.page))
            again.sort()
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
