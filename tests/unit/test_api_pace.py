"""How a listing follows the server: the rules one by one, and whole listings
against modelled servers on a clock of their own."""

import json
import random
import threading
import time
import weakref
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest

from kofin.core.http import HttpError, ServerUnreachable, TimedOut, Unauthorized
from kofin.sync.backends.api import pace
from kofin.sync.backends.api.pace import IDS, MUSIC, VIDEO, Answer, Pace, Page, walk

PATIENCE = 30.0


class Modelled:
    """A Jellyfin that takes ``fixed`` seconds for a page and ``each`` for an
    item of it, ``uneven`` of that more or less from page to page.
    ``sharing(n)`` is how much n pages at once slow one another, and
    ``weather(now)`` how much slower the server is for a while. A page nobody
    waits for any more runs to its end all the same."""

    def __init__(
        self, total, fixed, each, sharing, weather=lambda now: 1.0, uneven=0.0
    ):
        self.total, self.fixed, self.each = total, fixed, each
        self.sharing, self.weather = sharing, weather
        self.uneven, self.chance = uneven, random.Random(total)
        self.now = 0.0
        self.running = {}  # page -> seconds of work left
        self.waited_for = {}  # page -> when it was asked for
        self.answers = []
        self.asked = []
        self.longest = self.wasted = 0.0
        self.most_abandoned = self.widest = 0

    def _run(self, until):
        """Work until a page is done or given up on, or ``until``."""
        stop = min([until, *(at + PATIENCE for at in self.waited_for.values())])
        done, first = float("inf"), None
        if self.running:
            slow = self.sharing(len(self.running)) * self.weather(self.now)
            first = min(self.running, key=self.running.get)
            done = self.now + self.running[first] * slow
            for page in self.running:
                work = (min(done, stop) - self.now) / slow
                self.running[page] -= work
                if page not in self.waited_for:
                    self.wasted += work
        self.now = min(done, stop)
        if done <= stop:
            del self.running[first]
            self._end(first)
        for page, at in list(self.waited_for.items()):
            if self.now >= at + PATIENCE:
                self._end(page, TimedOut("slow"))
        abandoned = sum(page not in self.waited_for for page in self.running)
        self.most_abandoned = max(self.most_abandoned, abandoned)

    def _end(self, page, error=None):
        began = self.waited_for.pop(page, None)
        if began is None:
            return
        items = 0 if error else max(0, min(page.limit, self.total - page.start))
        if not error:
            self.longest = max(self.longest, self.now - began)
        total = None if error else self.total
        self.answers.append(Answer(page, None, items, total, error, began, self.now))

    def ask(self, page):
        assert page not in self.running
        self.asked.append(page)
        uneven = self.chance.uniform(1 - self.uneven, 1 + self.uneven)
        self.running[page] = (self.fixed + self.each * page.limit) * uneven
        self.waited_for[page] = self.now
        self.widest = max(self.widest, len(self.waited_for))

    def answer(self):
        while not self.answers:
            self._run(float("inf"))
        return self.answers.pop(0)

    def rest(self, seconds):
        until = self.now + seconds
        while self.now < until:
            self._run(until)
        return False

    def list(self, bounds=VIDEO, pacing=None):
        """List everything; the pages must be whole and in order."""
        pacing = pacing or Pace(bounds)
        at = 0
        for answer in walk(self, pacing, self.rest):
            assert answer.page.start == at
            at += answer.items
        assert at == self.total
        return pacing


def many_cores(n):
    """What a page costs beside others on a server with cores to spare."""
    return {1: 1.0, 2: 1.34, 3: 1.76, 4: 2.42}.get(n, 2.42 + 0.8 * (n - 4))


def one_at_a_time(n):
    """A small server, where pages at once only share what there is."""
    return max(1, n) * (1 + 0.15 * max(0, n - 1))


@pytest.mark.parametrize(
    "bounds, total, fixed, each, before",
    [
        # ``before``: two hundred at a time (five hundred songs), three at once.
        (VIDEO, 1834, 0.07, 0.026, 31),
        (VIDEO, 5075, 0.08, 0.0165, 52),
        (MUSIC, 22381, 0.22, 0.00185, 31),
    ],
)
@pytest.mark.parametrize("uneven", [0.0, 0.25])
def test_a_quick_server_is_listed_as_fast_as_ever(
    bounds, total, fixed, each, before, uneven
):
    server = Modelled(total, fixed, each, many_cores, uneven=uneven)
    server.list(bounds)
    assert server.now < before * 1.05
    assert server.longest < pace.TARGET * 1.5
    assert server.widest == pace.WIDEST


def test_pages_that_only_share_what_there_is_are_asked_for_one_at_a_time():
    """A server as quick, with one core to spare."""
    server = Modelled(1834, 0.07, 0.026, lambda n: n)
    pacing = server.list()
    assert pacing.width == 1
    assert sum(1 for page in server.asked if page) < 25


def test_a_slow_server_is_listed_in_small_pages_one_at_a_time():
    """A Raspberry Pi serving from a network share: a page of two hundred
    takes it fifty seconds, so it never answered one in time."""
    server = Modelled(1935, 0.7, 0.25, one_at_a_time)
    pacing = server.list()
    assert server.now < 620
    assert server.most_abandoned == 0
    assert server.longest < pace.SLOW * pace.TARGET * 1.5
    assert pacing.width == 1 and pacing.size < 25
    # Tried side by side once, and not again.
    assert sum(1 for p in server.asked if p.limit) < 1935 / 15


@pytest.mark.parametrize("seed", [1, 3, 4, 5, 8])
def test_a_server_that_was_only_starting_is_not_asked_for_three_for_ever(seed):
    """Four times as slow as it will be when the first pages are asked for,
    so each page more in flight seems to pay. It has one core, and none does."""
    server = Modelled(
        1935, 0.3, 0.25, lambda n: n, lambda now: max(1, 4 - now / 20), 0.25
    )
    server.chance = random.Random(seed)
    pacing = server.list()
    assert server.widest == pace.WIDEST
    assert pacing.width == 1 and pacing.size > 12


def test_a_server_that_slows_down_half_way_is_waited_for():
    """Eight times slower for three minutes, as a library scan makes it: the
    page that went unanswered is not asked for again while it still runs."""

    def weather(now):
        return 8.0 if 60 <= now < 240 else 1.0

    server = Modelled(1935, 0.7, 0.25, one_at_a_time, weather)
    server.list()
    assert server.most_abandoned <= 1
    assert server.now < 1000


def test_a_server_six_times_slower_still_is_listed():
    server = Modelled(300, 2.0, 1.5, one_at_a_time)
    server.list()
    assert server.most_abandoned <= 1


class Scripted:
    """Answers by rule: ``fail(page, nth)`` is the error of a page, if any."""

    def __init__(self, total, fail=lambda page, nth: None, most=10**6, took=5.0):
        self.total, self.fail, self.most, self.took = total, fail, most, took
        self.asked, self.rests, self.events, self.flying = [], [], [], []
        self.now = 0.0

    def ask(self, page):
        self.events.append("asked %d" % page.start)
        self.asked.append(page)
        self.flying.append((page, len(self.asked), self.now))

    def answer(self):
        page, nth, began = self.flying.pop(0)
        self.now = max(self.now, began + self.took)
        error = self.fail(page, nth)
        items = max(0, min(page.limit, self.most, self.total - page.start))
        return Answer(
            page,
            None,
            0 if error else items,
            None if error else self.total,
            error,
            began,
            self.now,
        )

    def rest(self, seconds):
        self.rests.append(seconds)
        return False

    def list(self, pacing, total=None):
        handed = []
        for answer in walk(self, pacing, self.rest, total):
            self.events.append("took %d" % answer.page.start)
            handed.append((answer.page.start, answer.items))
        return handed


def test_a_page_the_server_could_not_finish_is_halved_and_asked_for_alone():
    slow = {(25, 25)}

    def fail(page, nth):
        if tuple(page) in slow:
            slow.clear()
            return TimedOut("no answer")

    server = Scripted(100, fail)
    assert server.list(Pace(VIDEO)) == [(0, 25), (25, 13), (38, 12), (50, 13)] + [
        (63, 13),
        (76, 13),
        (89, 11),
    ]
    assert server.rests == [pace.REST]
    assert [tuple(p) for p in server.asked[:4]] == [
        (0, 25),
        (25, 25),
        (25, 13),
        (38, 12),
    ]


@pytest.mark.parametrize("status", pace.OVERRUN_STATUSES)
def test_a_proxys_timeout_is_the_servers(status):
    server = Scripted(40, lambda p, n: HttpError(status, "late") if n == 1 else None)
    assert server.list(Pace(VIDEO))[0] == (0, 13)
    assert server.rests == [pace.REST]


def test_only_the_page_that_failed_is_asked_for_again():
    """The pages beside it were answered: they are kept, and handed over in
    their place."""
    pacing = Pace(VIDEO)
    pacing.width = 3

    def fail(page, nth):
        return TimedOut("no answer") if tuple(page) == (25, 25) and nth < 5 else None

    server = Scripted(100, fail)
    handed = server.list(pacing)
    assert [start for start, _ in handed] == [0, 25, 38, 50, 75]
    assert [tuple(p) for p in server.asked] == [
        (0, 25),
        (25, 25),
        (50, 25),
        (75, 25),
        (25, 13),
        (38, 12),
    ]


def test_a_listing_ends_at_the_fourth_setback_in_a_row():
    server = Scripted(100, lambda page, nth: TimedOut("no answer"))
    with pytest.raises(TimedOut):
        server.list(Pace(VIDEO))
    assert [p.limit for p in server.asked] == [25, 13, 7, 5]
    assert server.rests == [pace.REST] * 3


def test_an_answer_between_two_setbacks_starts_the_count_again():
    failing = {2, 3, 4, 6, 7, 8}
    server = Scripted(
        100, lambda page, nth: TimedOut("no answer") if nth in failing else None
    )
    assert sum(items for _, items in server.list(Pace(VIDEO))) == 100


@pytest.mark.parametrize(
    "retry_after, rests",
    [
        (7.0, [7.0, 7.0, 7.0]),
        (500.0, [pace.BUSY_MOST] * 3),
        (None, [5.0, 10.0, 20.0]),
    ],
)
@pytest.mark.parametrize("status", pace.BUSY_STATUSES)
def test_a_busy_server_is_given_the_time_it_asks_for(status, retry_after, rests):
    """The same page again: it was put off, not too much."""
    server = Scripted(
        60,
        lambda page, nth: (
            HttpError(status, "busy", retry_after) if nth <= 3 else None
        ),
    )
    handed = server.list(Pace(VIDEO))
    assert server.rests == rests
    assert [p.limit for p in server.asked[:4]] == [25] * 4
    assert sum(items for _, items in handed) == 60


def test_any_other_failure_ends_the_listing_at_once():
    server = Scripted(100, lambda page, nth: Unauthorized("no") if nth == 2 else None)
    with pytest.raises(Unauthorized):
        server.list(Pace(VIDEO))
    assert not server.rests and len(server.asked) == 2


def test_what_answered_beside_the_page_that_ended_a_listing_is_handed_over():
    """The listing goes on from there; a page after the gap is no use to it."""

    class LastFirst(Scripted):
        """The page that fails is answered ahead of those asked for before."""

        def answer(self):
            self.flying.sort(key=lambda asked: asked[0].start != 75)
            return super().answer()

    server = LastFirst(
        200,
        lambda page, nth: ServerUnreachable("no route") if page.start == 75 else None,
    )
    pacing = Pace(VIDEO._replace(most=25), widest=4)
    pacing.width = 4
    handed = []
    with pytest.raises(ServerUnreachable):
        for answer in walk(server, pacing, server.rest):
            handed.append(answer.page.start)
    assert [page.start for page in server.asked] == [0, 25, 50, 75, 100]
    assert handed == [0, 25, 50]


def test_a_stop_during_a_rest_asks_for_nothing_more():
    server = Scripted(100, lambda page, nth: TimedOut("no answer"))
    with pytest.raises(InterruptedError):
        list(walk(server, Pace(VIDEO), lambda seconds: True))
    assert len(server.asked) == 1


def test_a_server_that_caps_its_pages_sets_their_size():
    server = Scripted(40, most=7)
    handed = server.list(Pace(VIDEO))
    assert handed == [(at, min(7, 40 - at)) for at in range(0, 40, 7)]


@pytest.mark.parametrize("width", [1, 3])
@pytest.mark.parametrize(
    "bounds, most", [(VIDEO, 25), (VIDEO, 30), (VIDEO, 50), (MUSIC, 100), (MUSIC, 250)]
)
def test_a_cap_is_found_however_late_a_page_runs_into_it(bounds, most, width):
    """Pages grow, and the first may be short of it: the rest of each page
    cut is asked for again, every row once and in order."""
    pacing = Pace(bounds)
    pacing.width = width
    server = Scripted(1210, most=most, took=1.0)
    at = 0
    for start, items in server.list(pacing):
        assert start == at
        at += items
    assert at == 1210
    assert (pacing.size, pacing.bounds.most) == (most, most)
    over = [page for page in server.asked if page.limit > most]
    assert len(over) <= pace.WIDEST


def test_a_page_cut_short_after_a_longer_one_is_no_cap():
    """The server has handed out as many at once: the caller, which proves
    deletions by the listing, is given the page as it is."""

    class Loses(Scripted):
        def answer(self):
            answer = super().answer()
            lost = answer.page.start == 50
            return answer._replace(items=answer.items - lost)

    pacing = Pace(VIDEO._replace(most=25))
    handed = list(walk(Loses(100, took=1.0), pacing, lambda seconds: False))
    assert [(a.page.limit, a.items) for a in handed] == [(25, 25)] * 2 + [
        (25, 24),
        (25, 25),
    ]
    assert pacing.bounds.most == 25


def test_the_next_page_is_asked_for_before_the_last_is_taken():
    server = Scripted(60)
    server.list(Pace(VIDEO))
    assert server.events[:4] == ["asked 0", "asked 25", "took 0", "asked 50"]


def test_a_page_is_asked_for_as_soon_as_another_answers():
    """Three in flight, and never a wait for the slowest of three."""
    pacing = Pace(VIDEO._replace(most=25))
    pacing.width = 3
    server = Scripted(200)
    server.list(pacing)
    first = ["asked 0", "asked 25", "asked 50", "asked 75", "took 0"]
    assert server.events[:5] == first
    assert server.events[5:9] == ["asked 100", "took 25", "asked 125", "took 50"]


def test_a_listing_gone_on_with_begins_where_it_is_told():
    server = Scripted(100)
    handed = [
        (answer.page.start, answer.items)
        for answer in walk(server, Pace(VIDEO), server.rest, start=60)
    ]
    assert handed == [(60, 25), (85, 15)]
    capped = Scripted(100, most=7)
    handed = [
        (answer.page.start, answer.items)
        for answer in walk(capped, Pace(VIDEO), capped.rest, start=80)
    ]
    assert handed == [(80, 7), (87, 7), (94, 6)]
    late = Scripted(300, most=40, took=1.0)
    at = 110
    for answer in walk(late, Pace(VIDEO), late.rest, start=at):
        assert answer.page.start == at
        at += answer.items
    assert at == 300


@pytest.mark.parametrize("seconds", [29.0, 60.0])
def test_few_pages_wait_behind_one_that_hangs(seconds):
    """Whether it answers after all or is given up on. They are a page's rows
    each, as they came."""
    server = Modelled(6616, 0.05, 0.0095, lambda n: 1.0)
    ask, answer = server.ask, server.answer
    given = taken = most = at = 0

    def asked(page):
        ask(page)
        if len(server.asked) == 20:
            server.running[page] = seconds

    def answered():
        nonlocal given, most
        got = answer()
        given += got.error is None
        most = max(most, given - taken)
        return got

    server.ask, server.answer = asked, answered
    for page in walk(server, Pace(VIDEO), server.rest):
        assert page.page.start == at
        at += page.items
        taken += 1
    assert at == 6616
    assert server.widest == pace.WIDEST and most <= pace.AHEAD * pace.WIDEST


@pytest.mark.parametrize(
    "bounds, total, fixed, each, nth",
    [
        # All but the last hang while one more at once is on trial.
        (VIDEO, 5075, 0.08, 0.0165, 3),
        (VIDEO, 1834, 0.07, 0.026, 3),
        (MUSIC, 26770, 0.22, 0.00185, 4),
        (MUSIC, 26770, 0.22, 0.00185, 15),
    ],
)
def test_a_page_that_hangs_by_itself_costs_its_own_time(
    bounds, total, fixed, each, nth
):
    """Its connection stalled, and the server answered others meanwhile: it is
    asked for as much at once as before."""

    def listed(hangs):
        server = Modelled(total, fixed, each, many_cores, uneven=0.25)
        ask = server.ask

        def asked(page):
            ask(page)
            if hangs and len(server.asked) == nth:
                server.running[page] = 14.0  # some 25 s beside two others

        server.ask = asked
        server.list(bounds)
        return server.now

    assert listed(True) < listed(False) + 20


def test_two_pages_that_hang_together_are_both_let_off():
    """The first of them to answer is no news of the other."""
    pacing = Pace(VIDEO)
    pacing.width, pacing.size = 3, 50
    for start, began, ended in (
        (100, 1.0, 6.0),
        (150, 1.1, 6.1),
        (0, 0.0, 25.0),
        (50, 0.1, 26.0),
    ):
        page = Page(start, 50)
        pacing.answered(Answer(page, None, 50, 5000, None, began, ended))
    assert (pacing.width, pacing.size) == (3, 50)


class Fickle:
    """Pages that answer in any order, hang, fail and are cut at a cap."""

    def __init__(self, seed):
        self.dice = random.Random(seed)
        self.total = self.dice.choice([0, 1, 26, self.dice.randrange(1500)])
        self.most = self.dice.choice([10**6, 10**6, 7, 40])
        self.trouble = self.dice.choice([0, 0.05, 0.3])
        self.flying, self.now, self.asked = [], 0.0, 0
        self.given = self.taken = self.held = 0

    def ask(self, page):
        self.asked += 1
        assert self.asked < 3000, "asks for ever"
        took = self.dice.choice([0.5, 1.0, 1.0, 1.5, 25.0])
        self.flying.append((self.now + took, self.asked, page, self.now))

    def answer(self):
        self.flying.sort()
        when, _, page, began = self.flying.pop(0)
        self.now = max(self.now, when)
        if self.dice.random() < self.trouble:
            error = self.dice.choice([TimedOut("slow"), HttpError(503, "busy")])
            return Answer(page, None, 0, None, error, began, self.now)
        self.given += 1
        self.held = max(self.held, self.given - self.taken)
        items = max(0, min(page.limit, self.most, self.total - page.start))
        return Answer(page, None, items, self.total, None, began, self.now)

    def rest(self, seconds):
        self.now += seconds
        return False


@pytest.mark.parametrize("bounds", [VIDEO, MUSIC, VIDEO._replace(most=25)])
def test_whatever_the_server_does_a_listing_is_whole_or_fails(bounds):
    """Deletions are proved by it: it never just ends."""
    whole = 0
    for seed in range(400):
        server, at = Fickle(seed), 0
        try:
            for answer in walk(server, Pace(bounds), server.rest):
                start, limit = answer.page
                assert start == at, seed
                assert answer.items == min(limit, server.total - start), seed
                at += answer.items
                server.taken += 1
        except (TimedOut, HttpError):
            assert server.trouble, seed
            continue
        assert at == server.total, seed
        assert server.held <= pace.AHEAD * pace.WIDEST, seed
        whole += 1
    assert whole > 300


@pytest.mark.parametrize("bounds", [VIDEO, MUSIC])
def test_a_listing_gone_on_with_is_whole_or_fails_too(bounds):
    for seed in range(300):
        server = Fickle(seed)
        at = begun = server.dice.randrange(server.total + 1)
        try:
            pages = walk(server, Pace(bounds), server.rest, server.total, start=begun)
            for answer in pages:
                start, limit = answer.page
                assert start == at, seed
                assert answer.items == min(limit, server.total - start), seed
                at += answer.items
                server.taken += 1
        except (TimedOut, HttpError):
            assert server.trouble, seed
            continue
        assert at == server.total, seed
        assert server.held <= pace.AHEAD * pace.WIDEST, seed


def test_a_listing_of_known_length_asks_for_no_more_than_it():
    server = Scripted(0, took=1.0)
    server.total = 120
    assert server.list(Pace(IDS, 1), total=120) == [(0, 50), (50, 50), (100, 20)]
    nothing = Scripted(0)
    assert nothing.list(Pace(IDS, 1), total=0) == [] and not nothing.asked


class Answers:
    """Answers given to a Pace by hand: one to every page it has in flight,
    all asked for together and ``took`` seconds on the way."""

    def __init__(self, pacing):
        self.pacing, self.now = pacing, 0.0

    def __call__(self, took, *pages, total=9999):
        pacing = self.pacing
        pages = pages or [Page(0, pacing.size)] * pacing.width
        began, self.now = self.now, self.now + took
        for page in pages:
            items = min(page.limit, total - page.start)
            pacing.answered(Answer(page, None, items, total, None, began, self.now))


def test_a_page_grows_and_shrinks_towards_the_target():
    pacing = Pace(VIDEO, widest=1)
    answers = Answers(pacing)
    answers(1.0)
    assert pacing.size == 50  # doubled at most
    answers(pace.TARGET)
    assert pacing.size == 50
    answers(7.5)
    assert pacing.size == 33
    answers(29.0)
    assert pacing.size == 16  # halved at most
    for _ in range(6):
        answers(29.0)
    assert pacing.size == VIDEO.least


def test_pages_in_flight_together_grow_and_shrink_the_next_one_once():
    pacing = Pace(MUSIC)
    pacing.width = 3
    answers = Answers(pacing)
    answers(0.2)
    assert pacing.size == 200
    answers(9.0)
    assert pacing.size == 111


def test_a_short_last_page_never_makes_the_next_listing_ask_for_more():
    pacing = Pace(VIDEO)
    answers = Answers(pacing)
    answers(0.2, Page(9996, 3))
    assert pacing.size == VIDEO.first
    answers(9.0, Page(9996, 3))
    assert pacing.size == VIDEO.first // 2


@pytest.mark.parametrize("took", [0.001, 0.2, pace.TARGET])
def test_a_listing_shorter_than_a_page_says_nothing_of_the_next(took):
    """Three artists, before the albums and the songs."""
    pacing = Pace(MUSIC)
    Answers(pacing)(took, Page(0, MUSIC.first), total=3)
    assert (pacing.size, pacing.width) == (MUSIC.first, 1)


def test_a_wider_one_that_does_not_pay_is_undone_for_good():
    pacing = Pace(VIDEO._replace(first=50, most=50))
    answers = Answers(pacing)
    answers(4.0)
    answers(4.0)
    assert pacing.width == 2
    answers(7.6)
    answers(7.6)  # 1.05 times the items a second
    assert pacing.width == 1
    for _ in range(6):
        answers(4.0)
    assert pacing.width == 1


def test_a_wider_one_is_judged_by_its_own_pages():
    """Two are in flight when a third is tried: they were asked for beside one
    another, and a listing's last page is short."""
    pacing = Pace(VIDEO._replace(first=50, least=50, most=50))
    answers = Answers(pacing)
    for took in (4.0, 4.0, 4.0, 4.0):
        answers(took)
    assert pacing.width == 3
    late = Answer(Page(0, 50), None, 50, 9999, None, answers.now - 1, answers.now + 9)
    for _ in range(2 * pace.ROUNDS * 3):
        pacing.answered(late)
    answers(9.0, *[Page(9989, 10)] * 6)
    assert pacing.width == 3
    answers(4.0)
    answers(4.0)
    assert pacing.width == 3 and pacing._below is None


def test_a_wider_one_that_paid_has_to_show_it_again_ever_more_rarely():
    pacing = Pace(VIDEO._replace(first=50, least=50, most=50), widest=2)
    answers = Answers(pacing)
    widths = []
    for _ in range(60):
        widths.append(pacing.width)
        answers(4.0)  # two at once as quick as one
    tried = [at for at in range(1, 60) if widths[at] < widths[at - 1]]
    assert tried == [10, 28]
    # It stops paying: undone at the next look, for good.
    for _ in range(80):
        answers(4.0 * pacing.width)
    assert pacing.width == 1 and pacing.widest == 1


@pytest.mark.parametrize("widest", [1, 3])
def test_no_page_is_kept_for_what_it_told(widest):
    """A page holds its rows as the server sent them, and a listing is
    hundreds of pages."""

    class Rows(list):
        pass

    pacing, kept = Pace(MUSIC, widest), []
    for at in range(200):
        rows = Rows()
        kept.append(weakref.ref(rows))
        pacing.answered(Answer(Page(at, 100), rows, 100, 99999, None, at, at + 1.0))
        del rows
    assert not any(ref() is not None for ref in kept)


def test_a_trial_left_open_by_one_listing_is_not_judged_by_the_next():
    """Seasons cost the server a third of what movies do."""
    pacing = Pace(VIDEO._replace(first=50, most=50))
    answers = Answers(pacing)
    answers(1.0)
    answers(1.0)
    assert pacing.width == 2
    pacing.begin()
    assert pacing.width == 1
    answers(4.0)
    answers(4.0)
    assert pacing.width == 2


def test_a_width_that_paid_is_narrowed_when_the_server_slows_and_tried_again():
    pacing = Pace(VIDEO._replace(first=50, most=50), widest=2)
    answers = Answers(pacing)
    for took in (2.0, 2.0, 2.2, 2.2):
        answers(took)
    assert pacing.width == 2
    answers(11.0)
    assert pacing.width == 1
    pacing.size = 50
    answers(2.0)
    pacing.size = 50
    answers(2.0)
    assert pacing.width == 2


def test_a_listing_over_the_wire_outlasts_a_server_too_slow_for_its_first_page(
    monkeypatch,
):
    """The real transport and clients, with a second for five minutes: pages
    share one core, and each is finished whether or not it is waited for."""
    from kofin.core import http as transport
    from kofin.core.api import Api
    from kofin.sync.backends.api import library

    patience, each, total = 0.15, 0.008, 60
    lock, running, most = threading.Lock(), [0], [0]

    class Slow(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_GET(self):
            query = parse_qs(urlsplit(self.path).query)
            start, limit = int(query["StartIndex"][0]), int(query["Limit"][0])
            ids = range(start, min(start + limit, total))
            with lock:
                running[0] += 1
                most[0] = max(most[0], running[0])
            time.sleep(len(ids) * each)
            with lock:
                running[0] -= 1
            rows = [{"Id": "m%d" % i, "Type": "Movie", "Name": "M"} for i in ids]
            body = json.dumps({"TotalRecordCount": total, "Items": rows}).encode()
            try:
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except OSError:
                pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Slow)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(transport, "DEFAULT_TIMEOUT", (6.0, patience))
    monkeypatch.setattr(pace, "REST", patience)
    monkeypatch.setattr(pace, "TARGET", patience / 2)
    url = "http://127.0.0.1:%d" % server.server_port

    def client():
        return Api(transport.Http(), url, "Kodi", "dev", "1", "token", "user")

    try:
        rows = library.fetch_kind(client(), "lib", "Movie", api_factory=client)
    finally:
        server.shutdown()
        server.server_close()
    assert [row["Id"] for row in rows] == ["m%d" % i for i in range(total)]
    assert most[0] <= 2
