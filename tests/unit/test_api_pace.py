"""How a listing follows the server: the rules one by one, and whole listings
against modelled servers on a clock of their own."""

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest

from kofin.core.http import HttpError, TimedOut, Unauthorized
from kofin.sync.backends.api import pace
from kofin.sync.backends.api.pace import IDS, MUSIC, VIDEO, Answer, Pace, Page, walk

PATIENCE = 30.0


class Modelled:
    """A Jellyfin that takes ``fixed`` seconds for a page and ``each`` for an
    item of it. ``sharing(n)`` is how much n pages at once slow one another,
    and ``weather(now)`` how much slower the server is for a while. A page
    nobody waits for any more runs to its end all the same."""

    def __init__(self, total, fixed, each, sharing, weather=lambda now: 1.0):
        self.total, self.fixed, self.each = total, fixed, each
        self.sharing, self.weather = sharing, weather
        self.now = 0.0
        self.running = {}  # number -> [seconds of work left, whether waited for]
        self.asked = []
        self.longest = self.wasted = 0.0
        self.most_abandoned = self.widest = 0

    def _run(self, until):
        """Work until the first page waited for is done, or ``until``."""
        while self.running:
            slow = self.sharing(len(self.running)) * self.weather(self.now)
            number, (left, _) = min(self.running.items(), key=lambda kv: kv[1][0])
            stop = min(self.now + left * slow, until)
            for job in self.running.values():
                job[0] -= (stop - self.now) / slow
                if not job[1]:
                    self.wasted += (stop - self.now) / slow
            finished, self.now = self.now + left * slow <= until, stop
            if not finished:
                return None
            if self.running.pop(number)[1]:
                return number
        self.now = until
        return None

    def ask(self, pages):
        def answers():
            began, waiting, got = self.now, {}, {}
            for page in pages:
                self.asked.append(page)
                number = len(self.asked)
                work = self.fixed + self.each * page.limit
                self.running[number] = [work, True]
                waiting[number] = page
            self.widest = max(self.widest, len(pages))
            while waiting:
                number = self._run(began + PATIENCE)
                if number is None:
                    for number, page in waiting.items():
                        self.running[number][1] = False
                        got[page] = Answer(
                            page, None, 0, None, TimedOut("slow"), began, self.now
                        )
                    waiting = {}
                    abandoned = sum(not job[1] for job in self.running.values())
                    self.most_abandoned = max(self.most_abandoned, abandoned)
                    continue
                page = waiting.pop(number)
                items = max(0, min(page.limit, self.total - page.start))
                self.longest = max(self.longest, self.now - began)
                got[page] = Answer(page, None, items, self.total, None, began, self.now)
            return [got[page] for page in pages]

        return answers

    def rest(self, seconds):
        until = self.now + seconds
        while self.now < until:
            self._run(until)
        return False

    def list(self, bounds=VIDEO, pacing=None):
        """List everything; the pages must be whole and in order."""
        pacing = pacing or Pace(bounds)
        at = 0
        for answer in walk(self.ask, pacing, self.rest):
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
def test_a_quick_server_is_listed_as_fast_as_ever(bounds, total, fixed, each, before):
    server = Modelled(total, fixed, each, many_cores)
    server.list(bounds)
    assert server.now < before * 1.1
    assert server.longest < pace.TARGET * 1.2
    assert server.widest == pace.WIDEST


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
        self.asked, self.rests, self.events = [], [], []

    def ask(self, pages):
        self.events.append("asked %s" % [tuple(p) for p in pages])
        self.asked.extend(pages)

        def answers():
            got = []
            for page in pages:
                error = self.fail(page, len(self.asked))
                items = max(0, min(page.limit, self.most, self.total - page.start))
                got.append(
                    Answer(
                        page,
                        None,
                        0 if error else items,
                        None if error else self.total,
                        error,
                        0.0,
                        self.took,
                    )
                )
            return got

        return answers

    def rest(self, seconds):
        self.rests.append(seconds)
        return False

    def list(self, pacing, total=None):
        handed = []
        for answer in walk(self.ask, pacing, self.rest, total):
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


def test_a_stop_during_a_rest_asks_for_nothing_more():
    server = Scripted(100, lambda page, nth: TimedOut("no answer"))
    with pytest.raises(InterruptedError):
        list(walk(server.ask, Pace(VIDEO), lambda seconds: True))
    assert len(server.asked) == 1


def test_a_server_that_caps_its_pages_sets_their_size():
    server = Scripted(40, most=7)
    handed = server.list(Pace(VIDEO))
    assert handed == [(at, min(7, 40 - at)) for at in range(0, 40, 7)]


def test_the_next_round_is_asked_for_before_the_last_is_taken():
    server = Scripted(60, took=5.0)
    server.list(Pace(VIDEO))
    assert server.events[:4] == [
        "asked [(0, 25)]",
        "asked [(25, 25)]",
        "took 0",
        "asked [(50, 10)]",
    ]


def test_a_listing_gone_on_with_begins_where_it_is_told():
    server = Scripted(100)
    handed = [
        (answer.page.start, answer.items)
        for answer in walk(server.ask, Pace(VIDEO), server.rest, start=60)
    ]
    assert handed == [(60, 25), (85, 15)]
    capped = Scripted(100, most=7)
    handed = [
        (answer.page.start, answer.items)
        for answer in walk(capped.ask, Pace(VIDEO), capped.rest, start=80)
    ]
    assert handed == [(80, 7), (87, 7), (94, 6)]


def test_a_listing_of_known_length_asks_for_no_more_than_it():
    server = Scripted(0, took=1.0)
    server.total = 120
    assert server.list(Pace(IDS, 1), total=120) == [(0, 50), (50, 50), (100, 20)]
    nothing = Scripted(0)
    assert nothing.list(Pace(IDS, 1), total=0) == [] and not nothing.asked


def _round(pacing, took, items=None, count=None):
    count = count or pacing.width
    items = pacing.size if items is None else items
    pacing.answered(
        [
            Answer(Page(0, pacing.size), None, items, 9999, None, 0.0, took)
            for _ in range(count)
        ]
    )


def test_a_page_grows_and_shrinks_towards_the_target():
    pacing = Pace(VIDEO)
    _round(pacing, 1.0)
    assert pacing.size == 50  # doubled at most
    _round(pacing, pace.TARGET)
    assert pacing.size == 50
    _round(pacing, 7.5)
    assert pacing.size == 33
    _round(pacing, 29.0)
    assert pacing.size == 16  # halved at most
    for _ in range(6):
        _round(pacing, 29.0)
    assert pacing.size == VIDEO.least


def test_a_short_last_page_never_makes_the_next_listing_ask_for_more():
    pacing = Pace(VIDEO)
    _round(pacing, 0.2, items=3)
    assert pacing.size == VIDEO.first
    _round(pacing, 9.0, items=3)
    assert pacing.size < VIDEO.first


def test_a_wider_round_that_does_not_pay_is_undone_for_good():
    pacing = Pace(Pace(VIDEO).bounds._replace(first=50, most=50))
    _round(pacing, 4.0)
    _round(pacing, 4.0)
    assert pacing.width == 2
    _round(pacing, 7.6)
    _round(pacing, 7.6)  # 1.05 times the items a second
    assert pacing.width == 1
    for _ in range(6):
        _round(pacing, 4.0)
    assert pacing.width == 1


def test_a_trial_left_open_by_one_listing_is_not_judged_by_the_next():
    """Seasons cost the server a third of what movies do."""
    pacing = Pace(VIDEO._replace(first=50, most=50))
    _round(pacing, 1.0)
    _round(pacing, 1.0)
    assert pacing.width == 2
    pacing.begin()
    assert pacing.width == 1
    _round(pacing, 4.0)
    _round(pacing, 4.0)
    assert pacing.width == 2


def test_a_width_that_paid_is_narrowed_when_the_server_slows_and_tried_again():
    pacing = Pace(VIDEO._replace(first=50, most=50), widest=2)
    for took in (2.0, 2.0, 2.2, 2.2):
        _round(pacing, took)
    assert pacing.width == 2
    _round(pacing, 11.0)
    assert pacing.width == 1
    pacing.size = 50
    _round(pacing, 2.0)
    pacing.size = 50
    _round(pacing, 2.0)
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
