import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import requests

from kofin.core import http


class FakeResponse:
    def __init__(self, status=200, body=None):
        self.status_code = status
        self._body = body if body is not None else {}
        self.content = b"x"

    def json(self):
        return self._body


class FakeSession:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(http.time, "sleep", lambda seconds: None)


def make_http(monkeypatch, outcomes):
    transport = http.Http()
    session = FakeSession(outcomes)
    monkeypatch.setattr(transport, "session", lambda: session)
    return transport, session


def test_retries_then_succeeds(monkeypatch):
    transport, session = make_http(
        monkeypatch, [requests.ConnectionError("boom"), FakeResponse(200, {"ok": 1})]
    )
    response = transport.request("GET", "http://s/x")
    assert response.json() == {"ok": 1}
    assert len(session.calls) == 2


def test_exhausted_retries_raise_unreachable(monkeypatch):
    transport, _ = make_http(monkeypatch, [requests.ConnectionError("boom")] * 3)
    with pytest.raises(http.ServerUnreachable):
        transport.request("GET", "http://s/x", retries=2)


def test_401_raises_unauthorized_without_retry(monkeypatch):
    transport, session = make_http(monkeypatch, [FakeResponse(401)])
    with pytest.raises(http.Unauthorized):
        transport.request("GET", "http://s/x")
    assert len(session.calls) == 1


def test_every_request_is_logged_for_counting(monkeypatch):
    """Live tests count requests from the log, so successes are logged too,
    not only failures."""
    lines = []
    monkeypatch.setattr(http.LOG, "debug", lambda msg, *a: lines.append(msg % a))

    response = FakeResponse(200, {"ok": 1})
    response.request = type("Sent", (), {"url": "http://s/Items?Ids=abc"})()
    transport, _ = make_http(monkeypatch, [response])
    transport.request("GET", "http://s/Items")

    assert any("Items?Ids=abc" in line and "-> 200" in line for line in lines)


def test_request_log_survives_a_response_without_a_request(monkeypatch):
    """Not every response object carries .request; fall back to the url."""
    lines = []
    monkeypatch.setattr(http.LOG, "debug", lambda msg, *a: lines.append(msg % a))

    transport, _ = make_http(monkeypatch, [FakeResponse(200, {"ok": 1})])
    transport.request("GET", "http://s/plain")

    assert any("http://s/plain" in line for line in lines)


def test_request_log_is_masked_like_every_other_line():
    """The log chokepoint must redact a token even if one reaches a URL."""
    from kofin.core import log as log_module

    log_module.register_secret("tok-secret-value")
    assert "tok-secret-value" not in log_module.mask(
        "http GET http://s/Items?api_key=tok-secret-value -> 200"
    )


def test_500_raises_http_error_with_status(monkeypatch):
    """A 500 is Jellyfin failing on the item itself — deterministic, so a
    replay would only add three backoffs per broken item to a walk."""
    transport, session = make_http(monkeypatch, [FakeResponse(500)])
    with pytest.raises(http.HttpError) as exc:
        transport.request("GET", "http://s/x")
    assert exc.value.status == 500
    assert len(session.calls) == 1


def test_a_transient_status_rides_the_retry_budget(monkeypatch):
    """A proxy answering 502/503/504 while Jellyfin restarts, or a 429 from
    a rate limiter, is "not now": it spends the same budget a connection
    failure does instead of killing the page outright."""
    transport, session = make_http(
        monkeypatch,
        [FakeResponse(503), FakeResponse(502), FakeResponse(200, {"ok": 1})],
    )
    response = transport.request("GET", "http://s/x")
    assert response.status_code == 200
    assert len(session.calls) == 3


def test_a_transient_status_that_never_clears_is_raised_as_itself(monkeypatch):
    transport, session = make_http(monkeypatch, [FakeResponse(503)] * 4)
    with pytest.raises(http.HttpError) as exc:
        transport.request("GET", "http://s/x")
    assert exc.value.status == 503
    assert len(session.calls) == 4  # one try plus the GET budget of three


def test_a_paced_request_left_unanswered_is_not_sent_again(monkeypatch):
    """Jellyfin finishes a page whether or not anybody waits for it: a second
    one is for the listing to decide, not the ladder."""
    transport, session = make_http(monkeypatch, [requests.ReadTimeout("slow")])
    with pytest.raises(http.TimedOut):
        transport.request("GET", "http://s/Items", paced=True)
    assert len(session.calls) == 1


@pytest.mark.parametrize("paced", [True, False])
def test_an_answer_that_stops_half_way_is_a_timeout_too(paced):
    """Once the headers have come, requests calls the silence after them a
    lost connection."""
    asked, over = [], threading.Event()

    class Stalls(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_GET(self):
            asked.append(self.path)
            self.send_response(200)
            self.send_header("Content-Length", "99")
            self.end_headers()
            self.wfile.write(b'{"Items": [')
            self.wfile.flush()
            over.wait(10)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Stalls)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with pytest.raises(http.ServerUnreachable) as raised:
            http.Http().request(
                "GET",
                "http://127.0.0.1:%d/Items" % server.server_port,
                timeout=(5, 0.1),
                retries=2,
                paced=paced,
            )
    finally:
        over.set()
        server.shutdown()
        server.server_close()
    assert isinstance(raised.value, http.TimedOut) is paced
    assert len(asked) == (1 if paced else 3)


def test_a_paced_request_rides_out_a_lost_connection(monkeypatch):
    transport, session = make_http(
        monkeypatch,
        [
            requests.ConnectionError("reset"),
            requests.ConnectTimeout("no route"),
            FakeResponse(200, {"ok": 1}),
        ],
    )
    response = transport.request("GET", "http://s/Items", paced=True)
    assert response.json() == {"ok": 1} and len(session.calls) == 3


@pytest.mark.parametrize(
    "header, seconds",
    [
        ("005", 5.0),
        ("120", 120.0),
        (None, None),
        ("Wed, 21 Oct 2026 07:28:00 GMT", None),
    ],
)
@pytest.mark.parametrize("status", http.RETRY_STATUSES)
def test_a_paced_request_hands_on_what_a_busy_server_asked_for(
    monkeypatch, status, header, seconds
):
    answer = FakeResponse(status)
    answer.headers = {"Retry-After": header} if header else {}
    transport, session = make_http(monkeypatch, [answer])
    with pytest.raises(http.HttpError) as raised:
        transport.request("GET", "http://s/Items", paced=True)
    assert (raised.value.status, raised.value.retry_after) == (status, seconds)
    assert len(session.calls) == 1


def test_any_other_request_is_replayed_after_a_read_timeout(monkeypatch):
    """A connection that died without a word is only noticed by one."""
    transport, session = make_http(
        monkeypatch, [requests.ReadTimeout("dead"), FakeResponse(200, {"ok": 1})]
    )
    assert transport.request("GET", "http://s/x").json() == {"ok": 1}
    assert len(session.calls) == 2


def test_post_is_never_retried_by_default(monkeypatch):
    """A replayed POST double-applies whenever the response was lost after the
    server acted: a second SyncPlay group, a queue item added twice, a second
    AutoOpenLiveStream transcode session nothing closes. Fail fast instead."""
    transport, session = make_http(monkeypatch, [requests.Timeout("boom")])
    with pytest.raises(http.ServerUnreachable):
        transport.request("POST", "http://s/Sessions/Playing")
    assert len(session.calls) == 1


def test_delete_gets_one_replay_by_default(monkeypatch):
    """A DELETE states an absolute fact, so one replay is safe and keeps
    unfavorite/mark-unplayed resilient to a dropped keep-alive socket."""
    transport, session = make_http(
        monkeypatch, [requests.ConnectionError("boom"), FakeResponse(204)]
    )
    transport.request("DELETE", "http://s/UserFavoriteItems/x")
    assert len(session.calls) == 2


def test_an_explicit_retries_still_wins_for_post(monkeypatch):
    """Callers that know their POST is an absolute-state write can opt back
    in; the per-method default only fills the blank."""
    transport, session = make_http(
        monkeypatch,
        [requests.ConnectionError("boom"), FakeResponse(200, {"ok": 1})],
    )
    response = transport.request("POST", "http://s/x", retries=2)
    assert response.json() == {"ok": 1}
    assert len(session.calls) == 2


# --- the streaming GET -------------------------------------------------------


class FakeStreamResponse:
    def __init__(self, status=200, chunks=(), headers=None):
        self.status_code = status
        self._chunks = list(chunks)
        self.headers = dict(headers or {})
        self.closed = False
        self.iter_sizes = []

    def iter_content(self, chunk_size):
        self.iter_sizes.append(chunk_size)
        for chunk in self._chunks:
            if isinstance(chunk, Exception):
                raise chunk
            yield chunk

    def close(self):
        self.closed = True


def test_stream_yields_the_body_in_order(monkeypatch):
    response = FakeStreamResponse(
        200, [b"aa", b"bb", b"cc"], {"Content-Length": "6", "Content-Type": "video/mp4"}
    )
    transport, session = make_http(monkeypatch, [response])

    handle = transport.stream("http://s/Items/x/Download")

    assert list(handle.chunks()) == [b"aa", b"bb", b"cc"]
    assert response.iter_sizes == [http.STREAM_CHUNK_BYTES]
    assert handle.status == 200
    assert handle.header("content-length") == "6"  # case-insensitive
    assert handle.header("Missing") == ""
    method, url, kwargs = session.calls[0]
    assert kwargs["stream"] is True
    assert "Range" not in kwargs["headers"]


def test_stream_resumes_with_a_range_header(monkeypatch):
    transport, session = make_http(monkeypatch, [FakeStreamResponse(206, [b"tail"])])

    handle = transport.stream("http://s/Items/x/Download", start=1024)

    assert list(handle.chunks()) == [b"tail"]
    _, _, kwargs = session.calls[0]
    assert kwargs["headers"]["Range"] == "bytes=1024-"


def test_a_resume_names_the_file_it_resumes(monkeypatch):
    """If-Range rides with the Range alone: a request from byte zero takes
    the whole file whatever it is."""
    stamp = "Mon, 02 Nov 2026 10:00:00 GMT"
    transport, session = make_http(
        monkeypatch, [FakeStreamResponse(206), FakeStreamResponse(200)]
    )

    transport.stream("http://s/Items/x/Download", start=1024, if_range=stamp)
    transport.stream("http://s/Items/x/Download", if_range=stamp)

    resumed, whole = (kwargs["headers"] for _, _, kwargs in session.calls)
    assert resumed["If-Range"] == stamp
    assert "If-Range" not in whole and "Range" not in whole


def test_stream_416_means_already_complete(monkeypatch):
    """A resume offset at or past the end answers 416: for a download resume
    that is 'nothing left to fetch', not an error."""
    response = FakeStreamResponse(416)
    transport, _ = make_http(monkeypatch, [response])

    handle = transport.stream("http://s/Items/x/Download", start=999)

    assert handle.already_complete is True
    assert list(handle.chunks()) == []
    assert response.closed is True


def test_stream_hears_a_stop_between_chunks(monkeypatch):
    """The read timeout bounds a dead socket; the per-chunk abort check
    bounds a live one, so a stopping service never sits out a multi-GB
    body."""
    stopping = {"yes": False}
    transport = http.Http(abort=lambda: stopping["yes"])
    session = FakeSession([FakeStreamResponse(200, [b"one", b"two", b"three"])])
    monkeypatch.setattr(transport, "session", lambda: session)

    handle = transport.stream("http://s/big")
    drained = []
    with pytest.raises(http.ServerUnreachable):
        for chunk in handle.chunks():
            drained.append(chunk)
            stopping["yes"] = True

    assert drained == [b"one"]  # the chunk in flight, and nothing after


def test_stream_never_retries_and_maps_connect_failures(monkeypatch):
    """The manager owns retry and resume policy; a replayed multi-GB body is
    never the transport's call to make."""
    transport, session = make_http(monkeypatch, [requests.ConnectionError("boom")])
    with pytest.raises(http.ServerUnreachable):
        transport.stream("http://s/x")
    assert len(session.calls) == 1


def test_stream_maps_status_errors_and_closes(monkeypatch):
    forbidden = FakeStreamResponse(403)
    transport, _ = make_http(monkeypatch, [forbidden])
    with pytest.raises(http.Unauthorized):
        transport.stream("http://s/x")
    assert forbidden.closed is True

    broken = FakeStreamResponse(503)
    transport, _ = make_http(monkeypatch, [broken])
    with pytest.raises(http.HttpError) as raised:
        transport.stream("http://s/x")
    assert raised.value.status == 503
    assert broken.closed is True


def test_stream_maps_a_mid_body_death_to_unreachable(monkeypatch):
    """iter_content dresses a dying connection in several exception types
    (ChunkedEncodingError and friends); the caller sees one taxonomy."""
    response = FakeStreamResponse(
        200, [b"start", requests.exceptions.ChunkedEncodingError("died")]
    )
    transport, _ = make_http(monkeypatch, [response])

    handle = transport.stream("http://s/x")
    drained = []
    with pytest.raises(http.ServerUnreachable):
        for chunk in handle.chunks():
            drained.append(chunk)

    assert drained == [b"start"]


def test_importing_the_transport_does_not_import_requests():
    """Routes that never talk to the server still import this module through
    the Api plumbing, and requests is slow to import in Kodi's Python (no
    bytecode cache), so the import is deferred to first use. Checked in a
    subprocess so the suite's own imports cannot mask it."""
    lib = str(Path(__file__).resolve().parents[2] / "lib")
    code = (
        "import sys; sys.path.insert(0, %r); "
        "import kofin.core.http; "
        "assert 'requests' not in sys.modules, 'requests imported at module load'" % lib
    )
    subprocess.check_call([sys.executable, "-c", code])


# --- the retry ladder has to know when the service is stopping ---------------


def test_a_stopping_service_abandons_the_ladder_instead_of_replaying(monkeypatch):
    """Kodi will not finalise a script while a thread it started is alive, so
    a black-holed GET riding the whole ladder would hold the stop for all of
    it."""
    stopping = {"yes": False}
    transport = http.Http(abort=lambda: stopping["yes"])
    session = FakeSession([requests.ConnectionError("boom")] * 4)
    monkeypatch.setattr(transport, "session", lambda: session)

    stopping["yes"] = True
    # Its own type, so a caller can tell a stop from an outage.
    with pytest.raises(http.Abandoned) as raised:
        transport.request("GET", "http://s/x")

    assert len(session.calls) == 1  # the one in flight, and no replay
    assert "stopping" in str(raised.value)


def test_a_stop_during_backoff_does_not_start_another_get(monkeypatch):
    """sleep() cannot see the abort flag, so it is checked again after the
    backoff."""
    stopping = {"yes": False}

    def sleep(_seconds):
        stopping["yes"] = True

    monkeypatch.setattr(http.time, "sleep", sleep)
    transport = http.Http(abort=lambda: stopping["yes"])
    session = FakeSession([requests.ConnectionError("boom")] * 4)
    monkeypatch.setattr(transport, "session", lambda: session)

    with pytest.raises(http.ServerUnreachable) as raised:
        transport.request("GET", "http://s/x")

    assert len(session.calls) == 1
    assert "stopping" in str(raised.value)


def test_the_request_already_in_flight_is_still_allowed_to_answer(monkeypatch):
    """The abort bounds the replays; it must not cancel a call that is about
    to succeed, or a teardown would drop the last write of every session."""
    transport = http.Http(abort=lambda: True)
    session = FakeSession([FakeResponse(200, {"ok": 1})])
    monkeypatch.setattr(transport, "session", lambda: session)

    assert transport.request("GET", "http://s/x").json() == {"ok": 1}


def test_a_pause_that_answers_stop_ends_the_ladder_before_another_get(monkeypatch):
    """The service's pause ends the moment it stops, where a plain sleep held a
    stop for the rest of the backoff."""
    asked = []
    monkeypatch.setattr(http.time, "sleep", lambda seconds: 1 / 0)
    transport = http.Http(pause=lambda seconds: asked.append(seconds) or True)
    session = FakeSession([requests.ConnectionError("boom")] * 4)
    monkeypatch.setattr(transport, "session", lambda: session)

    with pytest.raises(http.Abandoned):
        transport.request("GET", "http://s/x")

    assert len(session.calls) == 1
    assert len(asked) == 1 and 0.5 <= asked[0] <= 0.75


def test_a_pause_waits_out_every_backoff_in_place_of_the_sleep(monkeypatch):
    asked = []
    monkeypatch.setattr(http.time, "sleep", lambda seconds: 1 / 0)
    transport = http.Http(pause=lambda seconds: asked.append(seconds) or False)
    session = FakeSession(
        [requests.ConnectionError("boom")] * 3 + [FakeResponse(200, {"ok": 1})]
    )
    monkeypatch.setattr(transport, "session", lambda: session)

    assert transport.request("GET", "http://s/x").json() == {"ok": 1}
    assert len(session.calls) == 4
    assert [low <= s <= low * 1.5 for low, s in zip((0.5, 1.0, 2.0), asked)] == [
        True
    ] * 3


def test_without_an_abort_the_ladder_is_unchanged(monkeypatch):
    """The plugin process has no teardown to serve and passes none."""
    transport, session = make_http(
        monkeypatch,
        [requests.ConnectionError("boom")] * 3 + [FakeResponse(200, {"ok": 1})],
    )
    assert transport.request("GET", "http://s/x").json() == {"ok": 1}
    assert len(session.calls) == 4
