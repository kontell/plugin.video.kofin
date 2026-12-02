"""The websocket client's connection edges.

Apart from the handshake, which runs against loopback servers, only the
callback bookkeeping is exercised — the socket itself is never opened. What
matters here is that one real drop produces exactly one disconnect callback,
because ``run_forever(reconnect=...)`` retries on its own and calls back
repeatedly while a server stays down.
"""

import base64
import hashlib
import re
import socket
import threading
import time

import pytest

from kofin.core.ws import WSClient, socket_url
from tests.unit.transportserver import ScriptedServer


@pytest.fixture
def client():
    events = {"connected": 0, "disconnected": 0}

    ws = WSClient(
        "http://server:8096",
        "auth",
        on_event=lambda message_type, data: None,
        on_connected=lambda: events.__setitem__("connected", events["connected"] + 1),
        on_disconnected=lambda: events.__setitem__(
            "disconnected", events["disconnected"] + 1
        ),
    )
    # _handle_open starts a keepalive thread against a real app object; the
    # flag bookkeeping is the part under test.
    ws._handle_open = lambda app: setattr(ws, "_connected", True) or ws._on_connected()
    return ws, events


def test_importing_the_client_does_not_poison_numpy():
    """Importing the client leaves shared interpreter state alone: ``import
    numpy`` must not be made to fail."""
    import importlib
    import sys

    sys.modules.pop("numpy", None)
    importlib.reload(sys.modules["kofin.core.ws"])

    assert sys.modules.get("numpy", "absent") is not None


def test_socket_url_follows_the_scheme():
    assert socket_url("http://server:8096") == "ws://server:8096/socket"
    assert socket_url("https://server:8096") == "wss://server:8096/socket"


def test_open_then_close_is_one_edge_each(client):
    ws, events = client

    ws._handle_open(None)
    ws._handle_close(None, 1006, "gone")

    assert events == {"connected": 1, "disconnected": 1}


def test_repeated_close_reports_once(client):
    """A server that stays down keeps failing to reconnect. Only the drop
    from an actually-open socket is a disconnection."""
    ws, events = client

    ws._handle_open(None)
    ws._handle_close(None, 1006, "gone")
    ws._handle_close(None, 1006, "still gone")
    ws._handle_close(None, 1006, "still gone")

    assert events["disconnected"] == 1


def test_close_without_a_prior_open_is_silent(client):
    ws, events = client

    ws._handle_close(None, 1006, "never connected")

    assert events["disconnected"] == 0


def test_reconnect_reports_both_edges_again(client):
    ws, events = client

    ws._handle_open(None)
    ws._handle_close(None, 1006, "gone")
    ws._handle_open(None)
    ws._handle_close(None, 1006, "gone again")

    assert events == {"connected": 2, "disconnected": 2}


def test_deliberate_stop_is_not_a_drop(client):
    """Shutting the service down must not toast "lost connection" at the user
    on the way out."""
    ws, events = client

    ws._handle_open(None)
    ws._stopping = True
    ws._handle_close(None, 1000, "bye")

    assert events["disconnected"] == 0


def test_disconnect_callback_is_optional():
    ws = WSClient(
        "http://server:8096",
        "auth",
        on_event=lambda message_type, data: None,
        on_connected=lambda: None,
    )
    ws._connected = True

    ws._handle_close(None, 1006, "gone")  # must not raise


def test_run_forever_keeps_pings_but_never_a_pong_deadline(monkeypatch):
    """Two settings are poison here: ping_timeout tears healthy connections
    down, because the server's own keepalive ping corrupts websocket-client's
    pong bookkeeping, and reconnect= swallows the close/error callbacks, so
    drops go unseen. The run loop owns reconnection; half-open detection is
    app-level (half_open)."""
    from kofin.core import ws as ws_module

    captured = {}
    timeouts = []

    class FakeApp:
        def __init__(self, *args, **kwargs):
            pass

        def run_forever(self, **kwargs):
            captured.update(kwargs)

        def close(self):
            pass

    class StopMonitor:
        def waitForAbort(self, seconds):
            return True

    monkeypatch.setattr(ws_module, "NoRedirectApp", FakeApp)
    monkeypatch.setattr(ws_module.websocket, "setdefaulttimeout", timeouts.append)
    monkeypatch.setattr(ws_module.xbmc, "Monitor", StopMonitor)

    client = WSClient(
        "http://s:8096",
        "auth",
        on_event=lambda message_type, data: None,
        on_connected=lambda: None,
    )
    client.run()

    assert captured == {"ping_interval": 10}
    assert timeouts == [10]


def test_no_monitor_is_alive_while_the_socket_runs(monkeypatch):
    """Kodi queues a callback per announcement for every Monitor object
    alive, in one process-wide queue that every Python thread walks, and a
    Monitor's callbacks leave it only when its own thread waits on it. This
    thread waits between attempts and never while the socket is up, so it
    may hold a Monitor for that wait alone."""
    import weakref

    from kofin.core import ws as ws_module

    alive = weakref.WeakSet()
    during_the_socket = []
    made = []
    waits = []

    class Monitor:
        def __init__(self):
            alive.add(self)
            made.append(id(self))

        def waitForAbort(self, seconds):
            waits.append(seconds)
            time.sleep(seconds)
            return len(made) >= 2

    class FakeApp:
        def __init__(self, *args, **kwargs):
            pass

        def run_forever(self, **kwargs):
            during_the_socket.append(len(alive))

        def close(self):
            pass

    monkeypatch.setattr(ws_module, "NoRedirectApp", FakeApp)
    monkeypatch.setattr(ws_module.websocket, "setdefaulttimeout", lambda seconds: None)
    monkeypatch.setattr(ws_module.xbmc, "Monitor", Monitor)
    monkeypatch.setattr(ws_module, "RECONNECT_SECONDS", 0.05)

    client = WSClient(
        "http://s:8096",
        "auth",
        on_event=lambda message_type, data: None,
        on_connected=lambda: None,
    )
    client.run()

    assert len(made) == 2  # one for each wait
    assert during_the_socket == [0, 0]
    assert all(0 < seconds <= ws_module.STOP_POLL_SECONDS for seconds in waits)


def test_stop_ends_the_wait_between_attempts(monkeypatch):
    """Nothing but Kodi's abort ends a waitForAbort early, so the wait goes in
    slices and stop() ends it within one, not after the wait's 10 s or the
    5 minutes after a refused session."""
    from kofin.core import ws as ws_module

    slices = []
    waiting = threading.Event()

    class Monitor:
        def waitForAbort(self, seconds):
            slices.append(seconds)
            waiting.set()
            time.sleep(min(seconds, 2.0))
            return False

    class FailedAttempt:
        def __init__(self, *args, **kwargs):
            self.sock = None

        def run_forever(self, **kwargs):
            pass

        def close(self):
            pass

    monkeypatch.setattr(ws_module, "NoRedirectApp", FailedAttempt)
    monkeypatch.setattr(ws_module.websocket, "setdefaulttimeout", lambda seconds: None)
    monkeypatch.setattr(ws_module.xbmc, "Monitor", Monitor)

    client = WSClient(
        "http://s:8096",
        "auth",
        on_event=lambda message_type, data: None,
        on_connected=lambda: None,
    )
    client.rejected = True
    client.start()
    assert waiting.wait(5)

    began = time.monotonic()
    client.stop()
    took = time.monotonic() - began

    assert not client.is_alive()
    assert took < 1.0
    assert all(0 < seconds <= ws_module.STOP_POLL_SECONDS for seconds in slices)


class _OneUpgrade:
    """A loopback server that completes one websocket handshake, sends one
    short text frame and a close frame, and waits for the client's close."""

    GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

    def __init__(self, text):
        self._text = text.encode("utf-8")
        self._listener = socket.create_server(("127.0.0.1", 0))
        self._listener.settimeout(10)
        self.url = "http://127.0.0.1:%d" % self._listener.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._thread.join(timeout=10)
        self._listener.close()

    def _serve(self):
        conn, _ = self._listener.accept()
        with conn:
            conn.settimeout(10)
            request = b""
            while b"\r\n\r\n" not in request:
                request += conn.recv(4096)
            key = re.search(rb"Sec-WebSocket-Key: *(\S+)", request, re.I).group(1)
            accept = base64.b64encode(hashlib.sha1(key + self.GUID).digest())
            conn.sendall(
                b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                b"Connection: Upgrade\r\nSec-WebSocket-Accept: " + accept + b"\r\n\r\n"
            )
            conn.sendall(bytes([0x81, len(self._text)]) + self._text + b"\x88\x00")
            conn.recv(4096)


def _run_once(monkeypatch, client):
    """One connection attempt of ``client.run()`` on websocket-client's real
    app, with its default timeout put back after."""
    from kofin.core import ws as ws_module

    class StopMonitor:
        def waitForAbort(self, seconds):
            return True

    class NoKeepAlive:
        def __init__(self, app, client):
            pass

        def start(self):
            pass

        def stop(self):
            pass

    monkeypatch.setattr(ws_module.xbmc, "Monitor", StopMonitor)
    monkeypatch.setattr(ws_module, "_KeepAlive", NoKeepAlive)
    previous = ws_module.websocket.getdefaulttimeout()
    try:
        client.run()
    finally:
        ws_module.websocket.setdefaulttimeout(previous)


def test_the_handshake_carries_the_user_agent(monkeypatch):
    """websocket-client sends no User-Agent of its own."""
    with ScriptedServer() as server:
        server.answer("/socket", 404)
        client = WSClient(
            server.url,
            'MediaBrowser Token="tok"',
            on_event=lambda message_type, data: None,
            on_connected=lambda: None,
            user_agent="Kodi/23.0 (X11; Linux x86_64)",
        )
        _run_once(monkeypatch, client)

    assert [h.get("User-Agent") for _, _, h, _ in server.requests] == [
        "Kodi/23.0 (X11; Linux x86_64)"
    ]


def test_a_redirected_handshake_takes_the_token_nowhere_else(monkeypatch):
    """websocket-client follows a redirected handshake with every header,
    the Authorization header included, and run_forever takes no option to
    stop it."""
    connected = []

    with ScriptedServer() as server, ScriptedServer() as elsewhere:
        moved = elsewhere.url.replace("http://", "ws://") + "/socket"
        server.answer("/socket", 301, headers={"Location": moved})
        client = WSClient(
            server.url,
            'MediaBrowser Token="tok"',
            on_event=lambda message_type, data: None,
            on_connected=lambda: connected.append(1),
        )
        _run_once(monkeypatch, client)

    assert [path for _, path, _, _ in server.requests] == ["/socket"]
    assert [h.get("Authorization") for _, _, h, _ in elsewhere.requests] == []
    assert connected == []


def test_an_upgrade_connects_and_delivers(monkeypatch):
    events = []
    edges = []

    with _OneUpgrade('{"MessageType": "LibraryChanged", "Data": {}}') as server:
        client = WSClient(
            server.url,
            'MediaBrowser Token="tok"',
            on_event=lambda message_type, data: events.append(message_type),
            on_connected=lambda: edges.append("connected"),
            on_disconnected=lambda: edges.append("disconnected"),
        )
        _run_once(monkeypatch, client)

    assert edges == ["connected", "disconnected"]
    assert events == ["LibraryChanged"]


def _liveness_client(events=None):
    return WSClient(
        "http://s:8096",
        "auth",
        on_event=(
            (lambda t, d: events.append((t, d)))
            if events is not None
            else (lambda t, d: None)
        ),
        on_connected=lambda: None,
    )


def test_half_open_recycles_only_a_silent_live_connection():
    """Silence past STALE_SECONDS on a connected socket closes it — the run
    loop then reconnects and on_open fires the catch-up. A fresh connection
    and a disconnected client are both left alone (the keepalive thread of a
    dead connection must not thrash the next one)."""
    import time as time_module

    from kofin.core import ws as ws_module

    closes = []

    class ClosableApp:
        def close(self):
            closes.append(1)

    client = _liveness_client()
    client._app = ClosableApp()

    client._connected = True
    client._last_inbound = time_module.monotonic()
    assert client.half_open() is False

    client._last_inbound = time_module.monotonic() - (ws_module.STALE_SECONDS + 5)
    assert client.half_open() is True
    assert closes == [1]

    client._connected = False
    assert client.half_open() is False
    assert closes == [1]


def test_a_stopped_client_dispatches_nothing():
    """Events arriving after stop() must be dropped, not handed over: the
    owner is mid-teardown, and the objects the callback reaches — the
    Library, the kofin database — may already be gone."""
    events = []
    client = _liveness_client(events)

    client._stopping = True
    client._handle_message(
        None, '{"MessageType": "LibraryChanged", "Data": {"ItemsAdded": ["x"]}}'
    )

    assert events == []


def test_a_connect_landing_after_stop_spawns_nothing():
    """A connect that completes while stop() runs must not restart the
    machinery — the keepalive it would spawn has no stop() left to run it
    down, and the thread it starts blocks Kodi's script finalisation."""
    connected = []
    client = WSClient(
        "http://s:8096",
        "auth",
        on_event=lambda t, d: None,
        on_connected=lambda: connected.append(1),
    )

    client._stopping = True
    client._handle_open(None)

    assert connected == []
    assert client._keepalive is None
    assert client._connected is False


class _EscalationHarness:
    """stop()'s decisions against stand-ins for the app, its socket and the
    thread: no real thread is needed."""

    def __init__(self, dies_on_wake: bool):
        self.trace = []
        harness = self

        class Raw:
            def shutdown(self, how):
                harness.trace.append("raw shutdown")

        class Sock:
            sock = Raw()

            def send_close(self):
                harness.trace.append("close frame")

            def shutdown(self):
                harness.trace.append("shutdown")

        class App:
            keep_running = True
            sock = Sock()

            def close(self):
                harness.trace.append("app.close")

        self.app = App()
        self.client = _liveness_client()
        self.client._app = self.app
        self._alive = True

        def is_alive():
            return self._alive

        def join(timeout=None):
            harness.trace.append("join")
            if dies_on_wake and "raw shutdown" in self.trace:
                self._alive = False
            if "shutdown" in self.trace:
                self._alive = False

        self.client.is_alive = is_alive  # type: ignore[method-assign]
        self.client.join = join  # type: ignore[method-assign]


def test_stop_wakes_the_read_loop_then_closes_the_socket():
    """A descriptor closed from this thread while run_forever waits in its
    select wakes nothing, and the loop waits out the select's timeout. stop()
    sends the close frame and shuts the socket down under the loop, and closes
    the socket once the loop has ended: the loop's teardown closes nothing
    once the close frame has gone."""
    harness = _EscalationHarness(dies_on_wake=True)

    harness.client.stop()

    assert harness.trace == ["close frame", "raw shutdown", "join", "shutdown"]
    assert harness.app.keep_running is False
    assert not harness.client.is_alive()


def test_stop_severs_the_socket_when_the_wake_does_not_end_the_thread():
    """A thread still in recv() outlives every deadline and blocks Kodi's
    script finalisation ("waiting on thread"), so stop() escalates to a
    raw-socket shutdown()."""
    harness = _EscalationHarness(dies_on_wake=False)

    harness.client.stop()

    assert harness.trace == [
        "close frame",
        "raw shutdown",
        "join",
        "shutdown",
        "join",
    ]
    assert not harness.client.is_alive()


class _SilentPeer:
    """A loopback server that completes one websocket handshake and then
    says nothing more, not even the reply to a close frame."""

    GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

    def __init__(self):
        self._listener = socket.create_server(("127.0.0.1", 0))
        self._listener.settimeout(10)
        self.url = "http://127.0.0.1:%d" % self._listener.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._thread.join(timeout=10)
        self._listener.close()

    def _serve(self):
        conn, _ = self._listener.accept()
        with conn:
            conn.settimeout(10)
            request = b""
            while b"\r\n\r\n" not in request:
                request += conn.recv(4096)
            key = re.search(rb"Sec-WebSocket-Key: *(\S+)", request, re.I).group(1)
            accept = base64.b64encode(hashlib.sha1(key + self.GUID).digest())
            conn.sendall(
                b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                b"Connection: Upgrade\r\nSec-WebSocket-Accept: " + accept + b"\r\n\r\n"
            )
            while conn.recv(4096):
                pass


def test_stop_ends_the_thread_without_waiting_on_the_server(monkeypatch):
    """The close handshake waits up to three seconds for the server's reply;
    the wake waits on nothing the server does."""
    import time as time_module

    from kofin.core import ws as ws_module

    class StopMonitor:
        def waitForAbort(self, seconds):
            return True

    class NoKeepAlive:
        def __init__(self, app, client):
            pass

        def start(self):
            pass

        def stop(self):
            pass

    monkeypatch.setattr(ws_module.xbmc, "Monitor", StopMonitor)
    monkeypatch.setattr(ws_module, "_KeepAlive", NoKeepAlive)
    previous = ws_module.websocket.getdefaulttimeout()
    connected = threading.Event()
    try:
        with _SilentPeer() as peer:
            client = WSClient(
                peer.url,
                "auth",
                on_event=lambda message_type, data: None,
                on_connected=connected.set,
            )
            client.start()
            assert connected.wait(10)

            raw = client._app.sock.sock
            began = time_module.monotonic()
            client.stop()
            took = time_module.monotonic() - began

            assert not client.is_alive()
            assert took < 1.5
            assert raw.fileno() == -1  # closed, not left to the garbage collector
    finally:
        ws_module.websocket.setdefaulttimeout(previous)


def test_every_inbound_frame_feeds_liveness_even_when_ignored():
    """The KeepAlive echoes the event filter discards are exactly the frames
    the liveness check lives on; an unparseable frame still proves the pipe."""
    events = []
    client = _liveness_client(events)
    client._last_inbound = 0.0

    client._handle_message(None, '{"MessageType": "KeepAlive"}')
    assert client._last_inbound > 0.0
    assert events == []  # still ignored as an event

    client._last_inbound = 0.0
    client._handle_message(None, "not-json")
    assert client._last_inbound > 0.0
    assert events == []


def test_each_attempt_builds_a_fresh_app(monkeypatch):
    """``WebSocketApp.teardown()`` is one-shot per instance (websocket-client
    1.6.4: ``has_done_teardown`` is set in __init__ and never reset by
    run_forever). So a reused app that saw a *failed connect* — setSock()
    assigns ``sock`` before connect() raises — keeps the dead socket, and the
    next run_forever raises "socket is already opened" straight out of this
    thread, so one connect failure would kill the websocket for the life of
    the Kodi process.
    """
    from kofin.core import ws as ws_mod

    built = []

    class FakeApp:
        def __init__(self, *args, **kwargs):
            built.append(self)
            self.sock = None

        def run_forever(self, **kwargs):
            raise ws_mod.websocket.WebSocketException("socket is already opened")

        def close(self):
            pass

    monkeypatch.setattr(ws_mod, "NoRedirectApp", FakeApp)
    monkeypatch.setattr("xbmc.Monitor.waitForAbort", lambda self, seconds=0: False)
    monkeypatch.setattr(ws_mod, "RECONNECT_SECONDS", 0.01)

    client = WSClient(
        "http://server:8096",
        "auth",
        on_event=lambda message_type, data: None,
        on_connected=lambda: None,
    )
    real_build = client._build_app

    def build_then_stop():
        app = real_build()
        if len(built) >= 2:
            client._stopping = True  # two attempts is enough to prove the point
        return app

    client._build_app = build_then_stop

    client.run()

    # The raise cost one attempt, not the thread, and the second attempt got
    # its own app rather than the poisoned one.
    assert len(built) == 2
    assert built[0] is not built[1]


def test_a_refused_handshake_marks_the_session_rejected_once():
    """401 and 403 on the handshake are the server refusing the session, not
    an outage: said once, and the retry backs off until a handshake succeeds."""
    import websocket as ws_lib

    from kofin.core import ws as ws_module

    rejected = []
    ws = WSClient(
        "http://server:8096",
        "auth",
        on_event=lambda message_type, data: None,
        on_connected=lambda: None,
        on_rejected=lambda: rejected.append(True),
    )
    ws._handle_error(
        None, ws_lib.WebSocketBadStatusException("Handshake status 403 Forbidden", 403)
    )
    ws._handle_error(
        None, ws_lib.WebSocketBadStatusException("Handshake status 403 Forbidden", 403)
    )

    assert ws.rejected is True and rejected == [True]
    assert ws_module.REJECTED_RETRY_SECONDS > ws_module.RECONNECT_SECONDS
    ws._handle_error(None, RuntimeError("a plain drop"))  # not a refusal
    assert rejected == [True]


def test_a_handshake_that_succeeds_clears_the_rejection(monkeypatch):
    ws = WSClient(
        "http://server:8096",
        "auth",
        on_event=lambda m, d: None,
        on_connected=lambda: None,
    )
    ws.rejected = True
    ws._stopping = True  # the open returns before the keepalive machinery
    ws._handle_open(None)
    assert ws.rejected is False
