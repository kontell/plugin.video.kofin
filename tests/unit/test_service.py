import json
import threading
import time

import pytest

from kofin.core import ipc, state
from kofin.core.urls import play_path
from kofin.service.main import LOST_TOAST_GRACE_SECONDS, Backoff, Service
from kofin.service.ports import DialogRefused
from tests.unit.fakes import FakeAddon, FakeLibrary, FakeWindow

# How long a stray worker is given to finish before it is called a leak. Only
# ever paid by a test that leaked one, and bounded so the guard cannot itself
# become the flake it exists to catch.
STRAY_WORKER_GRACE = 5


@pytest.fixture(autouse=True)
def kodi_fakes(monkeypatch):
    FakeAddon.store = {}
    FakeWindow.store = {}
    monkeypatch.setattr("xbmcaddon.Addon", FakeAddon)
    monkeypatch.setattr("xbmcgui.Window", FakeWindow)
    # Kodistubs' Monitor answers abortRequested() with True — a stub default,
    # not a simulation. These tests run against "Kodi is running", so the
    # default here is False; tests exercising the stop path raise it
    # per-instance.
    monkeypatch.setattr("xbmc.Monitor.abortRequested", lambda self: False)
    yield
    _refuse_stray_post_connect()


def _refuse_stray_post_connect():
    """Fail the test that leaves a post-connect worker running.

    ``_on_ws_connected`` spawns the pass on a thread and returns (see
    ``test_on_ws_connected_returns_while_the_slow_work_runs``), so a test that
    neither joins it (``_join_post_connect``) nor stubs ``_run_post_connect``
    hands the next test a live thread. Those workers
    carry a real ``Api`` whose server address is never set in this file, and
    they raise toasts and read settings into whichever test runs next.

    Named on the thread rather than tracked per service: the leak is only
    visible process-wide, and the teardown that catches it is the one
    belonging to the test that caused it.
    """
    for thread in threading.enumerate():
        if thread.name != "kofin-postconnect" or not thread.is_alive():
            continue
        thread.join(timeout=STRAY_WORKER_GRACE)
        assert not thread.is_alive(), (
            "a post-connect worker outlived its test: join it with "
            "_join_post_connect(service), or stub _run_post_connect"
        )


def test_backoff_doubles_to_ceiling():
    backoff = Backoff(start=5, ceiling=120)
    delays = [backoff.failed(now=0) for _ in range(7)]
    assert delays == [5, 10, 20, 40, 80, 120, 120]


def test_backoff_due_and_reset():
    backoff = Backoff(start=5, ceiling=120)
    assert backoff.due(0) is True
    backoff.failed(now=100)
    assert backoff.due(104) is False
    assert backoff.due(105) is True
    backoff.succeeded()
    assert backoff.due(0) is True
    assert backoff.failed(now=0) == 5


def _piers_capture():
    """What a Piers build answers the capability probe."""
    import json
    from pathlib import Path

    return json.loads(
        (
            Path(__file__).parents[2]
            / "docs/research/kofin-or/phase0/capabilities.json"
        ).read_text()
    )["result"]


def _kodi23_capture():
    """The Piers capture as a Kodi 23 build carrying the kontell/xbmc changes
    answers it: every feature of the contract, on."""
    capture = _piers_capture()
    capture["application"]["version"]["major"] = 23
    capture["system_addons"] = {"xbmc.addon": "22.90.701", "xbmc.python": "3.2.0"}
    methods = capture["methods"]
    methods["VideoLibrary.SetSeasonDetails"]["params"].append({"name": "plot"})
    methods["VideoLibrary.SetEpisodeDetails"]["params"].append({"name": "tag"})
    methods["VideoLibrary.RemoveMovieSet"] = {"params": [{"name": "setid"}]}
    methods["Player.SetTempo"] = {
        "params": [{"name": "playerid"}, {"name": "tempo"}, {"name": "correction"}]
    }
    capture["notifications"] = {
        "Files.OnPlayCountChanged": {},
        "Files.OnResumePointChanged": {},
    }
    capture["types"]["Video.Fields.Episode"]["items"]["enums"].append("tag")
    capture["python_video_methods"].update(
        setHasVideoVersions=True, setIsDefaultVideoVersion=True
    )
    capture["python_music_methods"]["setDateAdded"] = True
    return capture


def _probe_answers(monkeypatch, capture, flags=True):
    """Kodi answering the real capability probe (capabilities.inspect) as
    ``capture`` says, its stream detail classes with or without setFlags."""
    from types import SimpleNamespace

    from kofin.sync.backends.api import capabilities

    monkeypatch.setattr(
        capabilities.kodirpc,
        "call",
        lambda method, params: (
            {
                "methods": capture["methods"],
                "notifications": capture.get("notifications", {}),
                "types": capture.get("types", {}),
            }
            if method == "JSONRPC.Introspect"
            else capture["application"]
        ),
    )

    def addon(name="plugin.video.kofin"):
        if name in capture["system_addons"]:
            return SimpleNamespace(
                getAddonInfo=lambda _: capture["system_addons"][name]
            )
        return FakeAddon()

    monkeypatch.setattr(capabilities.xbmcaddon, "Addon", addon)
    monkeypatch.setattr(
        capabilities.xbmcgui,
        "ListItem",
        lambda **kw: SimpleNamespace(
            getVideoInfoTag=lambda: SimpleNamespace(**capture["python_video_methods"]),
            getMusicInfoTag=lambda: SimpleNamespace(**capture["python_music_methods"]),
        ),
    )
    detail = SimpleNamespace(setFlags=lambda flags: None) if flags else object()
    monkeypatch.setattr(capabilities.xbmc, "AudioStreamDetail", detail, raising=False)
    monkeypatch.setattr(
        capabilities.xbmc, "SubtitleStreamDetail", detail, raising=False
    )


def test_piers_runs_the_baseline_with_every_kodi23_feature_off(monkeypatch):
    """One build for Piers and Kodi 23: Piers passes the baseline and native
    sync runs, and each feature a Kodi 23 change adds is off by name, with
    the probe that failed it named too. The same capture as a Kodi 23 with
    the changes turns every feature on."""
    from kofin.sync.backends.api import capabilities

    _probe_answers(monkeypatch, _piers_capture(), flags=False)
    report = capabilities.inspect()
    assert report["native_sync_enabled"] and report["errors"] == []
    assert report["features"] == {name: False for name in capabilities.FEATURES}
    for name, reason in (
        ("season_plot", "missing parameter VideoLibrary.SetSeasonDetails.plot"),
        ("episode_tags", "missing parameter VideoLibrary.SetEpisodeDetails.tag"),
        ("episode_tags", "missing field Video.Fields.Episode.tag"),
        ("remove_set", "missing method VideoLibrary.RemoveMovieSet"),
        (
            "video_versions",
            "missing Python capability python_video_methods.setHasVideoVersions",
        ),
        (
            "stream_flags",
            "missing Python capability python_stream_methods.AudioStreamDetail.setFlags",
        ),
        (
            "song_date_added",
            "missing Python capability python_music_methods.setDateAdded",
        ),
        ("asset_clean", "xbmc.python >= 3.2.0 is required"),
        ("tempo", "missing method Player.SetTempo"),
        ("file_events", "missing notification Files.OnPlayCountChanged"),
        ("file_events", "missing notification Files.OnResumePointChanged"),
    ):
        assert reason in report["missing"][name]
    assert capabilities.summary(report).startswith("on: none; off: season_plot (")
    _probe_answers(monkeypatch, _kodi23_capture())
    report = capabilities.inspect()
    assert report["native_sync_enabled"]
    assert report["features"] == {name: True for name in capabilities.FEATURES}
    assert capabilities.summary(report).endswith("; off: none")


def test_api_service_starts_selected_movies_on_kodi23_with_the_changes(
    tmp_path, monkeypatch
):
    """The start runs the real capability probe, a gate a scanner-only
    fixture bypasses."""
    import json

    from kofin.sync import private
    from kofin.sync.backends.api.library import Library

    capture = _kodi23_capture()
    assert "dirty" in capture["application"]["version"]["revision"]
    FakeAddon.store.update(
        serverAddress="http://fixture.invalid",
        serverId="server",
        userId="user",
        accessToken="fixture",
        librarySelection="movies",
        isLoggedIn="true",
    )
    monkeypatch.setattr(private, "addon_data_path", lambda: str(tmp_path))
    private.set_path_override("kofin", str(tmp_path / "kofin.db"))
    _probe_answers(monkeypatch, capture)
    started = []
    monkeypatch.setattr(Library, "start", lambda worker: started.append(worker))
    try:
        service = Service()
        service._prepare_api_backend()
        assert service._api_interfaces
        assert started == [service.library]
        assert isinstance(service.library, Library)
        report = json.loads((tmp_path / "api-capabilities.json").read_text())
        assert report["native_sync_enabled"]
        assert report["build_is_dirty"]
    finally:
        private.reset_overrides()


def test_a_library_of_the_sql_build_stops_the_start_and_says_so(tmp_path, monkeypatch):
    from kofin.core import settings
    from kofin.sync import private
    from kofin.sync.backends.api import status
    from kofin.sync.backends.api.library import Library
    from kofin.sync.catalogue import claim_backend

    FakeAddon.store.update(
        serverAddress="http://fixture.invalid",
        serverId="server",
        userId="user",
        accessToken="fixture",
        isLoggedIn="true",
    )
    monkeypatch.setattr(private, "addon_data_path", lambda: str(tmp_path))
    private.set_path_override("kofin", str(tmp_path / "kofin.db"))
    monkeypatch.setattr(settings, "localized", lambda i: {30420: "Off: %s"}.get(i, "x"))
    _probe_answers(monkeypatch, _kodi23_capture())
    started = []
    monkeypatch.setattr(Library, "start", lambda worker: started.append(worker))
    try:
        with private.Database() as db:
            claim_backend(db.cursor, "sql")
        Service()._prepare_api_backend()
    finally:
        private.reset_overrides()
    assert started == []
    assert status.read()["earlier"] is True


@pytest.mark.parametrize(
    "capture, published", [(_piers_capture, None), (_kodi23_capture, "true")]
)
def test_the_start_publishes_whether_this_kodi_has_fine_sync(
    tmp_path, monkeypatch, capture, published
):
    """settings.xml greys the fine-sync settings on this property: cleared on
    Piers and set on a Kodi 23 with the changes, whatever an earlier start
    left."""
    from kofin.sync import private

    monkeypatch.setattr("xbmcgui.Window", FakeWindow)
    FakeWindow.store = {} if published else {state.PROP_FEATURE_TEMPO: "true"}
    monkeypatch.setattr(private, "addon_data_path", lambda: str(tmp_path))
    private.set_path_override("kofin", str(tmp_path / "kofin.db"))
    _probe_answers(monkeypatch, capture(), flags=published is not None)
    try:
        Service()._prepare_api_backend()
    finally:
        private.reset_overrides()
    assert FakeWindow.store.get(state.PROP_FEATURE_TEMPO) == published


# --- pacing rebuilds of a sync manager that keeps dying -----------------------


def _paced_service(monkeypatch, clock):
    monkeypatch.setattr("kofin.service.main.time.time", lambda: clock[0])
    service = Service()
    starts = []
    monkeypatch.setattr(service, "_start_library", lambda: starts.append(clock[0]))
    return service, starts


def test_a_dead_manager_is_rebuilt_immediately_the_first_time(monkeypatch):
    clock = [1000.0]
    service, starts = _paced_service(monkeypatch, clock)
    service.library = FakeLibrary(stop_thread=True)

    service._recover_threads()

    assert starts == [1000.0]


def test_consecutive_failures_wait_out_the_backoff(monkeypatch):
    """A startup that fails within a second, forever, would otherwise be
    rebuilt every tick with an error toast each time, and toasts queue, so
    the wall would outlive the loop."""
    clock = [1000.0]
    service, starts = _paced_service(monkeypatch, clock)
    service.library = FakeLibrary(stop_thread=True)

    for _ in range(10):  # ten ticks inside the first 5 s rung
        service._recover_threads()
        clock[0] += 0.5

    assert starts == [1000.0]

    service._recover_threads()  # clock is at 1005.0: the rung is up
    assert starts == [1000.0, 1005.0]

    clock[0] = 1014.0  # inside the doubled 10 s rung
    service._recover_threads()
    assert starts == [1000.0, 1005.0]

    clock[0] = 1015.0
    service._recover_threads()
    assert starts == [1000.0, 1005.0, 1015.0]


def test_a_manager_that_gets_past_startup_resets_the_pacing(monkeypatch):
    clock = [1000.0]
    service, starts = _paced_service(monkeypatch, clock)
    service.library = FakeLibrary(stop_thread=True)

    service._recover_threads()  # immediate first rebuild arms the ladder
    assert starts == [1000.0]

    service.library = FakeLibrary(alive=True)
    service._recover_threads()  # healthy: the ladder resets

    clock[0] = 1001.0
    service.library = FakeLibrary(stop_thread=True)
    service._recover_threads()  # a fresh death rebuilds immediately again
    assert starts == [1000.0, 1001.0]


def test_a_failing_build_on_its_way_out_does_not_reset_the_pacing(monkeypatch):
    """run() raises stop_thread *before* startup_done on the failure path, so
    the moment a failing build is alive with startup_done set, stop_thread is
    already up — and must keep that brief window from resetting the ladder."""
    clock = [1000.0]
    service, starts = _paced_service(monkeypatch, clock)
    service.library = FakeLibrary(stop_thread=True)

    service._recover_threads()  # arm the ladder
    assert starts == [1000.0]

    clock[0] = 1001.0
    # alive but stopping: a failing build on its way out
    service.library = FakeLibrary(alive=True, stop_thread=True)
    service._recover_threads()  # alive but stopping: no reset

    clock[0] = 1002.0
    service.library = FakeLibrary(stop_thread=True)
    service._recover_threads()  # still inside the 5 s rung
    assert starts == [1000.0]


def _signed(service, payload=None):
    """A guarded message as kofin's own plugin process sends it."""
    import json

    body = dict(payload or {})
    body[ipc.NONCE_KEY] = service._ipc_nonce
    return json.dumps([body])


def test_restart_and_auth_notifications_set_flag(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "xbmcvfs.translatePath", lambda path: str(tmp_path / "ipc.nonce")
    )
    service = Service()
    assert service._restart_requested is False
    service.onNotification("someone.else", "Other.Restart", _signed(service))
    assert service._restart_requested is False
    service.onNotification(ipc.SENDER, "Other.Restart", _signed(service))
    assert service._restart_requested is True

    fresh = Service()
    fresh.onNotification(ipc.SENDER, "Other.AuthChanged", _signed(fresh))
    assert fresh._restart_requested is True


def test_a_forged_restart_is_dropped(monkeypatch, tmp_path):
    """Kodi passes the sender string through from whoever called NotifyAll —
    the builtin and the JSON-RPC method both — so kofin's own name proves
    nothing. Without the secret the destructive commands do not run."""
    monkeypatch.setattr(
        "xbmcvfs.translatePath", lambda path: str(tmp_path / "ipc.nonce")
    )
    service = Service()

    service.onNotification(ipc.SENDER, "Other.Restart", "[]")
    service.onNotification(ipc.SENDER, "Other.AuthChanged", '[{"_nonce": "guess"}]')

    assert service._restart_requested is False


def test_a_forged_library_removal_never_reaches_the_manager(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "xbmcvfs.translatePath", lambda path: str(tmp_path / "ipc.nonce")
    )
    service = Service()
    library = FakeLibrary()
    service.library = library
    monkeypatch.setattr(Service, "_start_library", lambda self: None)

    service.onNotification(ipc.SENDER, "Other.RemoveLibrary", '[{"Id": "lib1"}]')
    assert library.commands == []

    service.onNotification(
        ipc.SENDER, "Other.RemoveLibrary", _signed(service, {"Id": "lib1"})
    )
    assert library.commands == ["RemoveLibrary"]


def test_a_forged_update_or_sync_never_reaches_the_manager(monkeypatch, tmp_path):
    """UpdateLibrary with an empty payload plans a prune over the whole
    whitelist, and SyncLibrary is no message at all. Neither runs without
    the secret; the real Update button, which carries it, does."""
    monkeypatch.setattr(
        "xbmcvfs.translatePath", lambda path: str(tmp_path / "ipc.nonce")
    )
    service = Service()
    library = FakeLibrary()
    service.library = library
    monkeypatch.setattr(Service, "_start_library", lambda self: None)

    service.onNotification(ipc.SENDER, "Other.SyncLibrary", '[{"Id": "lib1"}]')
    service.onNotification(ipc.SENDER, "Other.UpdateLibrary", "[{}]")
    assert library.commands == []

    service.onNotification(ipc.SENDER, "Other.UpdateLibrary", _signed(service, {}))
    assert library.commands == ["UpdateLibrary"]
    assert library.payloads == [{}]


def test_the_secret_is_spent_at_the_door(monkeypatch, tmp_path):
    """A verified guarded command reaches the manager without its nonce.
    The library thread logs every command it dequeues, so a secret left in
    the payload would be printed into kodi.log."""
    monkeypatch.setattr(
        "xbmcvfs.translatePath", lambda path: str(tmp_path / "ipc.nonce")
    )
    service = Service()
    library = FakeLibrary()
    service.library = library
    monkeypatch.setattr(Service, "_start_library", lambda self: None)

    service.onNotification(
        ipc.SENDER, "Other.RepairLibrary", _signed(service, {"Id": "lib1"})
    )

    assert library.commands == ["RepairLibrary"]
    assert library.payloads == [{"Id": "lib1"}]
    assert ipc.NONCE_KEY not in library.payloads[0]


def test_settings_change_ignored_before_ready():
    """Kodi's startup settings-load fires onSettingsChanged with transient
    reads; the service must not act until the applier is ready, or a plain
    restart could prompt a library removal."""
    FakeAddon.store["contextBitrates"] = "3,10,20"
    service = Service()  # applier not ready
    FakeAddon.store["contextBitrates"] = "3"
    service.onSettingsChanged()
    assert state.PROP_CONTEXT_BITRATES not in FakeWindow.store


def test_a_stopped_generation_ignores_kodi_callbacks(monkeypatch):
    """Kodi calls a Monitor until the object is freed, and a stopped
    generation is not freed, so one a sign-in restart stopped would apply the
    library selection beside the live one."""
    handled = []
    monkeypatch.setattr(
        Service, "_kodi_screensaver_deactivated", lambda self, data: handled.append(1)
    )
    FakeAddon.store["contextBitrates"] = "3,10,20"
    service = Service()
    service.settings_apply.mark_ready()
    service._shutdown()

    FakeAddon.store["contextBitrates"] = "3"
    service.onSettingsChanged()
    service.onNotification("xbmc", "GUI.OnScreensaverDeactivated", "")

    assert FakeWindow.store.get(state.PROP_CONTEXT_BITRATES) != "3"
    assert handled == []


# --- SyncPlay wiring ---------------------------------------------------------


class RecordingSyncPlay:
    def __init__(self):
        self.events = []
        self.stopped = False

    def on_wake(self):
        self.events.append("on_wake")

    def on_sleep(self):
        self.events.append("on_sleep")

    def on_kodi_play(self, data):
        self.events.append(("on_kodi_play", data))

    def on_notification(self, message_type, data):
        self.events.append((message_type, data))

    def halt(self):
        self.events.append("halt")

    def stop(self, leave=True):
        self.stopped = True


def test_syncplay_disabled_builds_no_manager():
    service = Service()
    service._start_syncplay()
    assert service.syncplay is None
    assert service.player.syncplay is None


def test_syncplay_enabled_builds_and_attaches():
    FakeAddon.store["syncPlayEnabled"] = "true"
    service = Service()
    service._start_syncplay()
    try:
        assert service.syncplay is not None
        assert service.player.syncplay is service.syncplay
        assert service.remote.syncplay is service.syncplay
    finally:
        service._stop_syncplay()
    assert service.syncplay is None
    assert service.player.syncplay is None
    assert service.remote.syncplay is None


def test_a_restart_keeps_the_syncplay_group_and_the_next_generation_adopts_it(
    monkeypatch,
):
    service = Service()
    stopped = []

    class Manager:
        def stop(self, leave=True):
            stopped.append(leave)

    service.syncplay = Manager()
    service._restart_requested = True
    monkeypatch.setattr(service, "abortRequested", lambda: False)
    service._stop_syncplay()
    assert stopped == [False]

    service.syncplay = Manager()
    service._restart_requested = False
    service._stop_syncplay()
    assert stopped == [False, True]

    FakeAddon.store["syncPlayEnabled"] = "true"
    adopted = []

    class Built:
        def adopt_group(self, group_id):
            adopted.append(group_id)

        def publish_session_state(self, announce=False):
            pass

        def stop(self, leave=True):
            pass

    monkeypatch.setattr("kofin.syncplay.SyncPlayManager", lambda *a, **k: Built())
    monkeypatch.setattr("kofin.core.state.syncplay_group", lambda: "g7")
    cleared = []
    monkeypatch.setattr(
        "kofin.core.state.clear_syncplay_group", lambda: cleared.append(True)
    )
    service._start_syncplay()
    assert adopted == ["g7"] and cleared == [True]
    service._stop_syncplay()


def test_syncplay_toggle_applies_live():
    FakeAddon.store["syncPlayEnabled"] = "false"
    service = Service()
    service._online = True
    service.settings_apply.mark_ready()

    FakeAddon.store["syncPlayEnabled"] = "true"
    service.onSettingsChanged()
    assert service.syncplay is not None

    FakeAddon.store["syncPlayEnabled"] = "false"
    service.onSettingsChanged()
    assert service.syncplay is None


def test_syncplay_menu_ipc_runs_menu_thread(monkeypatch):
    import kofin.syncplay

    service = Service()
    manager = RecordingSyncPlay()
    service.syncplay = manager
    shown = []
    monkeypatch.setattr(kofin.syncplay, "show_menu", shown.append)

    service.onNotification(ipc.SENDER, "Other.SyncPlayMenu", "[]")

    menu_thread = service._syncplay_menu
    assert menu_thread is not None
    menu_thread.join(timeout=2)
    assert shown == [manager]


def test_syncplay_menu_without_manager_is_contained():
    service = Service()
    service.onNotification(ipc.SENDER, "Other.SyncPlayMenu", "[]")
    assert service._syncplay_menu is None


def test_who_is_watching_ipc_runs_picker_thread(monkeypatch):
    from kofin.service import whoswatching

    service = Service()
    shown = []
    monkeypatch.setattr(
        whoswatching, "show_picker", lambda api, creds, modal=None: shown.append(api)
    )

    service.onNotification(ipc.SENDER, "Other.WhoIsWatching", "[]")

    picker = service._who_is_watching
    assert picker is not None
    picker.join(timeout=2)
    assert shown == [service.api]


def test_who_is_watching_picker_failure_is_contained(monkeypatch):
    from kofin.service import whoswatching

    service = Service()

    def boom(api, creds, modal=None):
        raise RuntimeError("dialog exploded")

    monkeypatch.setattr(whoswatching, "show_picker", boom)

    service.onNotification(ipc.SENDER, "Other.WhoIsWatching", "[]")

    picker = service._who_is_watching
    assert picker is not None
    picker.join(timeout=2)  # the thread must not take the service down


def test_wake_and_sleep_forwarded():
    service = Service()
    manager = RecordingSyncPlay()
    service.syncplay = manager

    service.onNotification("xbmc", "GUI.OnScreensaverDeactivated", "")
    service.onNotification("xbmc", "System.OnWake", "")
    service.onNotification("xbmc", "System.OnSleep", "")

    assert manager.events == ["on_wake", "on_wake", "on_sleep"]


def test_player_onplay_forwarded_decoded():
    service = Service()
    manager = RecordingSyncPlay()
    service.syncplay = manager

    service.onNotification(
        "xbmc", "Player.OnPlay", '{"item": {"id": 42, "type": "movie"}}'
    )

    assert manager.events == [("on_kodi_play", {"item": {"id": 42, "type": "movie"}})]


def test_broken_syncplay_never_suppresses_the_sync_kick():
    """Screensaver fan-out: the library catch-up and the SyncPlay
    wake hook are independent — a broken manager can't eat the kick."""

    class ExplodingSyncPlay:
        def on_wake(self):
            raise RuntimeError("boom")

    service = Service()
    service.library = FakeLibrary()
    service.syncplay = ExplodingSyncPlay()

    service.onNotification("xbmc", "GUI.OnScreensaverDeactivated", "")

    assert service.library.commands == ["FastSync"]


def test_a_restart_leaves_the_play_to_the_next_generation(monkeypatch):
    """A sign-in restarts the service in the middle of a play, and the
    teardown clears the live state before the next generation exists. Its
    first tick reports the play Kodi goes on with."""
    FakeAddon.store.update(
        serverAddress="http://fixture.invalid", userId="user", accessToken="fixture"
    )
    monkeypatch.setattr("xbmc.getCondVisibility", lambda condition: False)
    claim = {
        "Id": "m1",
        "Type": "Movie",
        "Path": "http://fixture.invalid/Videos/m1/stream.mkv?static=true",
        "PlayMethod": "DirectStream",
        "PlaySessionId": "ps1",
        "MediaSourceId": "m1",
        "DeviceId": "dev1",
        "Runtime": 0,
        "CurrentPosition": 10.0,
    }
    old = Service()
    old.player._item = dict(claim)
    old._shutdown()

    new = Service()
    reported = []
    monkeypatch.setattr(new.api, "session_progress", reported.append)
    monkeypatch.setattr(new.player, "isPlaying", lambda: True)
    monkeypatch.setattr(new.player, "getPlayingFile", lambda: claim["Path"])
    monkeypatch.setattr(new.player, "getTime", lambda: 42.0)
    monkeypatch.setattr(new.player, "_start_ticker", lambda: None)
    try:
        new._tick()
        assert new.player._reporter.flush(5)
        assert new.player.current_item()["PlaySessionId"] == "ps1"
        assert [data["PositionTicks"] for data in reported] == [420_000_000]
    finally:
        new._shutdown()


def test_shutdown_stops_syncplay():
    service = Service()
    manager = RecordingSyncPlay()
    service.syncplay = manager
    service.player.syncplay = manager  # type: ignore[assignment]
    service._shutdown()
    assert manager.stopped is True
    assert service.syncplay is None
    assert service.player.syncplay is None


def test_shutdown_halts_syncplay_before_it_closes_the_dialogs(monkeypatch):
    """A SyncPlay dialog the teardown closes answers as if dismissed; halted
    first, SyncPlay reads that answer as the close and acts on nothing."""
    service = Service()
    manager = RecordingSyncPlay()
    service.syncplay = manager
    monkeypatch.setattr(
        service, "_close_dialogs", lambda: manager.events.append("close dialogs")
    )
    service._shutdown()
    assert manager.events[:2] == ["halt", "close dialogs"]
    assert manager.stopped is True


def test_the_syncplay_manager_opens_its_dialogs_through_the_service():
    FakeAddon.store["syncPlayEnabled"] = "true"
    service = Service()
    service._start_syncplay()
    try:
        assert service.syncplay is not None
        assert service.syncplay.modal == service.modal  # type: ignore[attr-defined]
    finally:
        service._stop_syncplay()


# --- connection notifications ------------------------------------------------


class RecordingDialog:
    raised = []
    icons = []

    def notification(self, heading, message, icon=None, time=None, sound=None):
        RecordingDialog.raised.append((heading, message))
        RecordingDialog.icons.append(icon)


@pytest.fixture
def toasts(monkeypatch):
    import xbmcgui

    RecordingDialog.raised = []
    RecordingDialog.icons = []
    monkeypatch.setattr(xbmcgui, "Dialog", RecordingDialog)
    monkeypatch.setattr(
        "kofin.core.settings.localized",
        lambda i: {
            30415: "Connected to %s",
            30416: "Lost connection",
            30417: "Restarting",
            30418: "Shutting down",
        }[i],
    )
    return RecordingDialog.raised


def _connected_service(monkeypatch):
    """A service past its first connect, with the post-connect pass stubbed
    (see test_connect_names_the_server for why it is not waited for)."""
    FakeAddon.store["notifyConnection"] = "true"
    FakeAddon.store["serverName"] = "minipie"
    service = Service()
    monkeypatch.setattr(service, "_run_post_connect", lambda: None)
    service._on_ws_connected()
    return service


def _expire_grace(service):
    """Backdate the drop so the next tick finds the grace already spent."""
    assert service._down_since is not None
    service._down_since = time.monotonic() - LOST_TOAST_GRACE_SECONDS


def _messages(toasts):
    return [message for _heading, message in toasts]


def test_a_lost_connection_is_announced_after_the_grace(toasts, monkeypatch):
    """The disconnect edge stamps the drop rather than toasting: one that
    heals inside the grace is not news. On an Android TV in standby it is
    routine — the socket recycles for hours and Kodi replays every queued
    toast at wake."""
    service = _connected_service(monkeypatch)

    service._on_ws_disconnected()
    service._maybe_announce_lost()
    assert _messages(toasts) == ["Connected to minipie"]  # the edge says nothing

    _expire_grace(service)
    service._maybe_announce_lost()
    assert _messages(toasts) == ["Connected to minipie", "Lost connection"]

    # Announced once: the stamp is consumed with the toast.
    assert service._down_since is None
    service._maybe_announce_lost()
    assert len(toasts) == 2


def test_the_service_tick_owns_the_lost_toast(toasts, monkeypatch, tmp_path):
    """No timer thread of its own: the loop that already answers a dropped
    socket's first question (_verify_online) answers the slower one too —
    so there is nothing to cancel at shutdown, and nothing outlives a test
    that only wanted the online flag flipped."""
    monkeypatch.setattr(
        "xbmcvfs.translatePath", lambda path: str(tmp_path / "ipc.nonce")
    )
    service = _connected_service(monkeypatch)

    class AliveApi:
        def probe_info(self):
            return {"ServerName": "still here"}

    service.api = AliveApi()
    service._on_ws_disconnected()
    _expire_grace(service)

    service._tick()

    assert _messages(toasts) == ["Connected to minipie", "Lost connection"]
    assert not [t for t in threading.enumerate() if t.name.startswith("kofin-lost")]


def test_a_blip_inside_the_grace_is_silent(toasts, monkeypatch):
    service = _connected_service(monkeypatch)

    service._on_ws_disconnected()
    service._on_ws_connected()  # healed inside the grace: no loss, no close-out
    assert service._down_since is None

    service._maybe_announce_lost()  # and nothing left behind for a later tick
    assert _messages(toasts) == ["Connected to minipie"]


def test_reconnect_after_an_announced_loss_is_announced(toasts, monkeypatch):
    service = _connected_service(monkeypatch)

    service._on_ws_disconnected()
    _expire_grace(service)
    service._maybe_announce_lost()
    service._on_ws_connected()

    assert _messages(toasts) == [
        "Connected to minipie",
        "Lost connection",
        "Connected to minipie",
    ]


def test_reconnect_after_a_server_notice_is_announced(toasts, monkeypatch):
    """ServerRestarting was shown, so the drop that follows is explained —
    and the recovery gets its close-out even though the socket healed inside
    the grace."""
    service = _connected_service(monkeypatch)

    service._on_ws_event("ServerRestarting", {})
    service._on_ws_disconnected()
    service._on_ws_connected()

    assert _messages(toasts) == [
        "Connected to minipie",
        "Restarting",
        "Connected to minipie",
    ]


def test_a_server_notice_stands_in_for_the_lost_toast(toasts, monkeypatch):
    """Restarting, then Lost, then Connected would be an edge pair again: the
    notice already said the server was going away, so the grace expiring
    adds nothing. The reconnect still gets its close-out."""
    service = _connected_service(monkeypatch)

    service._on_ws_event("ServerRestarting", {})
    service._on_ws_disconnected()
    _expire_grace(service)
    service._maybe_announce_lost()
    service._on_ws_connected()

    assert _messages(toasts) == [
        "Connected to minipie",
        "Restarting",
        "Connected to minipie",
    ]


def test_a_reconnect_racing_the_lost_toast_queues_behind_it(toasts, monkeypatch):
    """The lost toast is raised under the lock that decides it, so a
    reconnect on the websocket thread that lands mid-toast waits for it
    rather than announcing "Connected" before "Lost". This test parks one
    there and checks the order the user sees."""
    import xbmcgui

    service = _connected_service(monkeypatch)
    service._on_ws_disconnected()
    _expire_grace(service)

    reconnect = threading.Thread(target=service._on_ws_connected, name="reconnect")
    still_waiting = []

    class RacingDialog(RecordingDialog):
        def notification(self, heading, message, icon=None, time=None, sound=None):
            if message == "Lost connection":
                reconnect.start()
                reconnect.join(timeout=0.3)
                # Recorded rather than asserted: _connection_toast swallows
                # anything raised in here.
                still_waiting.append(reconnect.is_alive())
            super().notification(heading, message, icon, time, sound)

    monkeypatch.setattr(xbmcgui, "Dialog", RacingDialog)

    service._maybe_announce_lost()
    reconnect.join(timeout=5)

    assert not reconnect.is_alive()
    assert still_waiting == [True]
    assert _messages(toasts) == [
        "Connected to minipie",
        "Lost connection",
        "Connected to minipie",
    ]


def test_a_loss_pending_at_shutdown_is_never_announced(toasts, monkeypatch):
    service = _connected_service(monkeypatch)

    service._on_ws_disconnected()
    _expire_grace(service)
    service._shutdown()
    service._maybe_announce_lost()

    assert _messages(toasts) == ["Connected to minipie"]


def test_a_loss_is_silent_once_kodi_is_stopping(toasts, monkeypatch):
    """abortRequested is raised before _shutdown runs (the loop is what
    notices it), and a replacement generation may already be live: a tick
    caught in that window keeps quiet, the way the transports do."""
    service = _connected_service(monkeypatch)

    service._on_ws_disconnected()
    _expire_grace(service)
    monkeypatch.setattr(service, "abortRequested", lambda: True)
    service._maybe_announce_lost()

    assert _messages(toasts) == ["Connected to minipie"]


def test_connect_names_the_server(toasts, monkeypatch):
    """_on_ws_connected also waits on the monitor and registers capabilities;
    the toast is the part under test here, and it is raised on the calling
    thread — so the worker is stubbed out rather than waited for."""
    FakeAddon.store["notifyConnection"] = "true"
    FakeAddon.store["serverName"] = "minipie"
    service = Service()

    monkeypatch.setattr(service, "_run_post_connect", lambda: None)

    service._on_ws_connected()

    assert toasts == [("Kofin", "Connected to minipie")]


class _NoWaitMonitor:
    def waitForAbort(self, seconds=0):
        return False

    def abortRequested(self):
        return False


def _join_post_connect(service):
    """The connect callback spawns its work; tests that assert on the
    outcome wait for the pass to finish first."""
    assert service._post_connect is not None
    service._post_connect.join(timeout=10)
    assert not service._post_connect.is_alive()


def test_uncached_string_does_not_break_the_connect_callback(monkeypatch):
    """Kodi caches addon strings for the process lifetime, so an id added in
    this release renders without its placeholder until the next full restart.
    Formatting it must not raise out of _on_ws_connected and take
    capabilities registration and the SyncPlay rejoin down with a
    *notification*."""
    import xbmcgui

    RecordingDialog.raised = []
    monkeypatch.setattr(xbmcgui, "Dialog", RecordingDialog)
    monkeypatch.setattr("kofin.core.settings.localized", lambda i: "")

    FakeAddon.store["notifyConnection"] = "true"
    FakeAddon.store["serverName"] = "minipie"
    service = Service()

    registered = []
    monkeypatch.setattr(
        service, "_register_capabilities", lambda: registered.append(True)
    )
    monkeypatch.setattr("xbmc.Monitor", lambda: _NoWaitMonitor())

    service._on_ws_connected()
    _join_post_connect(service)

    assert registered == [True]
    assert RecordingDialog.raised == [("Kofin", "")]


def test_a_broken_dialog_does_not_break_the_connect_callback(monkeypatch):
    def explode():
        raise RuntimeError("no gui")

    monkeypatch.setattr("xbmcgui.Dialog", explode)
    monkeypatch.setattr("kofin.core.settings.localized", lambda i: "whatever")

    FakeAddon.store["notifyConnection"] = "true"
    service = Service()
    registered = []
    monkeypatch.setattr(
        service, "_register_capabilities", lambda: registered.append(True)
    )
    monkeypatch.setattr("xbmc.Monitor", lambda: _NoWaitMonitor())

    service._on_ws_connected()
    # registered is filled on the worker, and the callback returns before the
    # pass runs (see test_on_ws_connected_returns_while_the_slow_work_runs).
    _join_post_connect(service)

    assert registered == [True]


def test_server_restart_is_announced(toasts):
    FakeAddon.store["notifyConnection"] = "true"
    service = Service()

    service._on_ws_event("ServerRestarting", {})
    service._on_ws_event("ServerShuttingDown", {})

    assert [message for _heading, message in toasts] == [
        "Restarting",
        "Shutting down",
    ]


def test_only_connecting_is_good_news(toasts, monkeypatch):
    """Connecting carries the addon icon; losing the connection and a server
    going away are adverse, and read faster with Kodi's warning glyph."""
    import xbmcgui

    # The post-connect pass is stubbed, not waited for: every icon asserted
    # below is raised on the calling thread, and a live worker could put one
    # of its own between two of these reads of icons[-1].
    service = _connected_service(monkeypatch)
    assert RecordingDialog.icons[-1].endswith("icon.png")

    service._on_ws_disconnected()
    _expire_grace(service)
    service._maybe_announce_lost()
    assert RecordingDialog.icons[-1] == xbmcgui.NOTIFICATION_WARNING

    service._on_ws_event("ServerRestarting", {})
    assert RecordingDialog.icons[-1] == xbmcgui.NOTIFICATION_WARNING


def test_notifications_can_be_switched_off(toasts, monkeypatch):
    FakeAddon.store["notifyConnection"] = "false"
    FakeAddon.store["serverName"] = "minipie"
    service = Service()
    monkeypatch.setattr(service, "_run_post_connect", lambda: None)

    service._on_ws_connected()
    service._on_ws_disconnected()
    _expire_grace(service)
    service._maybe_announce_lost()
    service._on_ws_event("ServerRestarting", {})
    service._on_ws_connected()

    assert toasts == []


def test_lifecycle_message_does_not_reach_the_library(toasts):
    """A restart notice carries nothing the sync wants; it must not be
    mistaken for a library event."""
    FakeAddon.store["notifyConnection"] = "false"
    service = Service()

    class Boom:
        startup_done = True

        def added(self, ids):
            raise AssertionError("lifecycle message routed to the library")

        updated = removed = userdata = added

    service.library = Boom()
    service._on_ws_event("ServerRestarting", {})


# --- userdata belongs to one user --------------------------------------------


CONOR = "215f5fc3f7ff4a5581e8518b28203a4f"
COWATCHER = "c4bbf728450842f983f637ac870b1de6"


def _userdata_service(user_id=CONOR):
    FakeAddon.store["userId"] = user_id
    FakeAddon.store["notifyConnection"] = "false"
    service = Service()
    service.library = FakeLibrary()
    return service


def _message(user_id, item_id="11e6dabd26a8241c9e355306a5aa52bb"):
    return {
        "UserId": user_id,
        "UserDataList": [{"ItemId": item_id, "Played": True, "PlayCount": 1}],
    }


def test_our_own_userdata_is_applied():
    service = _userdata_service()

    service._on_ws_event("UserDataChanged", _message(CONOR))

    assert service.library.applied == [_message(CONOR)["UserDataList"]]


def test_a_co_watchers_userdata_is_not_applied():
    """Who's watching? attaches a co-watcher to this device's session, and
    Jellyfin then sends this client every userdata change of theirs — from
    their phone, a browser, another Kodi box — which must not land in this
    user's library."""
    service = _userdata_service(CONOR)

    service._on_ws_event("UserDataChanged", _message(COWATCHER))

    assert service.library.applied == []


def test_userdata_ownership_ignores_guid_formatting():
    """The same id arrives dashed or dashless depending on the endpoint."""
    service = _userdata_service("215F5FC3-F7FF-4A55-81E8-518B28203A4F")

    service._on_ws_event("UserDataChanged", _message(CONOR))

    assert len(service.library.applied) == 1


def test_userdata_without_a_subject_is_still_applied():
    """The field is Jellyfin's to send; dropping messages that lack it would
    silently stop userdata sync against a server that omits it."""
    service = _userdata_service()

    service._on_ws_event("UserDataChanged", {"UserDataList": [{"ItemId": "x"}]})

    assert service.library.applied == [[{"ItemId": "x"}]]


# --- reconnect catch-up ------------------------------------------------------


def _connected(service, monkeypatch):
    monkeypatch.setattr(service, "_register_capabilities", lambda: None)
    monkeypatch.setattr(service, "_connection_toast", lambda *a: None)
    monkeypatch.setattr("xbmc.Monitor", lambda: _NoWaitMonitor())
    service._on_ws_connected()
    _join_post_connect(service)


def test_reconnect_catches_up_on_missed_changes(monkeypatch):
    """LibraryChanged is fire-and-forget: anything the server sends while the
    socket is down is gone, and the socket reconnects silently."""
    service = Service()
    service.library = FakeLibrary()

    _connected(service, monkeypatch)

    assert service.library.commands == ["Reconnected"]


# --- Who's watching? restore on session attach -------------------------------


class RecordingSessionApi:
    def __init__(self, additional=None):
        self.user_id = "primary"
        self.additional = list(additional or [])
        self.added = []

    def device_sessions(self, device_id):
        return [
            {
                "Id": "sess1",
                "AdditionalUsers": [{"UserId": uid} for uid in self.additional],
            }
        ]

    def session_add_user(self, session_id, user_id):
        self.added.append(user_id)
        self.additional.append(user_id)


def test_ws_connect_restores_who_is_watching(monkeypatch):
    """A fresh session after restart has empty AdditionalUsers; the service
    re-attaches the set the picker saved, after capabilities attach the
    session."""
    FakeAddon.store["whoIsWatching"] = "u2,u4"
    api = RecordingSessionApi()
    service = Service()
    service.api = api
    service.credentials.device_id = "dev1"
    order = []

    monkeypatch.setattr(
        service, "_register_capabilities", lambda: order.append("capabilities")
    )
    monkeypatch.setattr(service, "_connection_toast", lambda *a: None)
    monkeypatch.setattr(
        service, "_catch_up_after_reconnect", lambda: order.append("catchup")
    )
    monkeypatch.setattr("xbmc.Monitor", lambda: _NoWaitMonitor())

    service._on_ws_connected()
    _join_post_connect(service)

    assert order == ["catchup", "capabilities"]
    assert api.added == ["u2", "u4"]


def test_ws_connect_skips_restore_when_nobody_saved(monkeypatch):
    FakeAddon.store.pop("whoIsWatching", None)
    api = RecordingSessionApi()
    service = Service()
    service.api = api
    service.credentials.device_id = "dev1"
    _connected(service, monkeypatch)
    assert api.added == []


def test_ws_connect_survives_a_broken_restore(monkeypatch):
    """Restore is best-effort: an unexpected failure must not block catch-up."""
    FakeAddon.store["whoIsWatching"] = "u2"
    service = Service()
    caught_up = []

    class BoomApi:
        user_id = "primary"

        def device_sessions(self, device_id):
            raise RuntimeError("session lookup exploded")

    service.api = BoomApi()
    service.credentials.device_id = "dev1"
    monkeypatch.setattr(service, "_register_capabilities", lambda: None)
    monkeypatch.setattr(service, "_connection_toast", lambda *a: None)
    monkeypatch.setattr(
        service, "_catch_up_after_reconnect", lambda: caught_up.append(True)
    )
    monkeypatch.setattr("xbmc.Monitor", lambda: _NoWaitMonitor())

    service._on_ws_connected()
    _join_post_connect(service)

    assert caught_up == [True]


def test_first_connect_does_not_double_up_with_startup(monkeypatch):
    """startup() runs the same catch-up a moment later; the library reports
    itself unfinished until then."""
    service = Service()
    service.library = FakeLibrary(startup_done=False)

    _connected(service, monkeypatch)

    assert service.library.commands == []


def test_reconnect_without_a_library_is_harmless(monkeypatch):
    service = Service()
    service.library = None

    _connected(service, monkeypatch)  # must not raise


def test_library_update_reaches_the_userdata_watcher():
    service = Service()
    service.credentials.is_logged_in = True
    submitted = []
    service.kodi_userdata.submit = submitted.append  # type: ignore[method-assign]

    service.onNotification(
        "xbmc",
        "VideoLibrary.OnUpdate",
        '{"item": {"id": 5910, "type": "episode"}, "playcount": 1}',
    )

    assert submitted == [{"item": {"id": 5910, "type": "episode"}, "playcount": 1}]


def test_library_update_ignored_while_logged_out():
    service = Service()
    service.credentials.is_logged_in = False
    submitted = []
    service.kodi_userdata.submit = submitted.append  # type: ignore[method-assign]

    service.onNotification(
        "xbmc", "VideoLibrary.OnUpdate", '{"id": 5910, "type": "episode"}'
    )

    assert submitted == []


@pytest.mark.parametrize("logged_in", [True, False])
def test_a_listing_rows_change_reaches_the_userdata_watcher(logged_in):
    service = Service()
    service.credentials.is_logged_in = logged_in
    submitted = []
    service.kodi_userdata.submit_row = submitted.append  # type: ignore[method-assign]
    changes = [
        ("Files.OnPlayCountChanged", {"file": "plugin://x", "playcount": 1}),
        (
            "Files.OnResumePointChanged",
            {"file": "plugin://x", "resume": {"position": 0.0, "total": 0.0}},
        ),
    ]

    for method, data in changes:
        service.onNotification("xbmc", method, json.dumps(data))

    assert submitted == ([data for _method, data in changes] if logged_in else [])


def test_a_rows_change_waits_on_this_generations_playback_of_it():
    service = Service()
    service.credentials.is_logged_in = True
    queued = []
    service.kodi_userdata._enqueue = queued.append  # type: ignore[method-assign]
    item_id = "0123456789abcdef0123456789abcdef"
    change = json.dumps({"file": play_path(item_id), "playcount": 1})

    service.onNotification("xbmc", "Files.OnPlayCountChanged", change)
    service.player._take_up({"Id": item_id}, play_path(item_id))  # of no known length
    service.onNotification("xbmc", "Files.OnPlayCountChanged", change)

    assert [edit.end for edit in queued] == [None, service.player._end]


# --- websocket post-connect worker -------------------------------------------


def test_on_ws_connected_returns_while_the_slow_work_runs(monkeypatch):
    """on_open is invoked from the websocket's own receive loop: for as long
    as it runs, nothing is read off the socket. The callback must spawn the
    post-connect work and return."""
    import threading

    service = Service()
    monkeypatch.setattr(service, "_connection_toast", lambda *a, **k: None)
    started = threading.Event()
    release = threading.Event()

    def slow_pass():
        started.set()
        release.wait(5)

    monkeypatch.setattr(service, "_run_post_connect", slow_pass)

    service._on_ws_connected()  # must not block on the pass

    assert started.wait(5)
    assert service._post_connect is not None and service._post_connect.is_alive()
    release.set()
    service._post_connect.join(5)
    assert not service._post_connect.is_alive()


def test_post_connect_reruns_once_for_a_connect_landing_mid_pass(monkeypatch):
    """A reconnect during the pass sets the pending flag; the worker runs one
    more full pass so the new session still gets capabilities and restore —
    neither skipped nor a second thread."""
    service = Service()
    service.syncplay = None
    calls = []
    state = {"reconnected": False}

    monkeypatch.setattr(service, "_register_capabilities", lambda: calls.append("caps"))
    monkeypatch.setattr(
        service, "_restore_additional_users", lambda: calls.append("restore")
    )

    def catch_up():
        calls.append("catchup")
        if not state["reconnected"]:
            state["reconnected"] = True
            service._post_connect_pending.set()

    monkeypatch.setattr(service, "_catch_up_after_reconnect", catch_up)
    monkeypatch.setattr("xbmc.Monitor", lambda: _NoWaitMonitor())

    service._post_connect_pending.set()
    service._run_post_connect()

    assert calls == ["catchup", "caps", "restore"] * 2


def test_the_catch_up_does_not_wait_for_the_session_to_settle(monkeypatch):
    """The settle is for the socket's session, which only the capabilities
    and the who's-watching restore attach to. A device that slept learns what
    the server gained from the catch-up alone, so it is asked for first, the
    parked edits ahead of it, and the settle counts from the connection."""
    import kofin.service.main as main_module

    service = Service()
    service.syncplay = None
    calls = []
    clock = [100.0]

    class Monitor:
        def abortRequested(self):
            return False

        def waitForAbort(self, seconds=0):
            calls.append(("wait", round(seconds, 3)))
            return False

    def replay():
        calls.append("replay")
        clock[0] += 0.5

    monkeypatch.setattr(main_module.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(service, "_replay_pending_userdata", replay)
    monkeypatch.setattr(
        service, "_catch_up_after_reconnect", lambda: calls.append("catchup")
    )
    monkeypatch.setattr(service, "_register_capabilities", lambda: calls.append("caps"))
    monkeypatch.setattr(
        service, "_restore_additional_users", lambda: calls.append("restore")
    )
    monkeypatch.setattr("xbmc.Monitor", Monitor)

    service._post_connect_pending.set()
    service._run_post_connect()

    assert calls == ["replay", "catchup", ("wait", 1.5), "caps", "restore"]


def test_a_replay_longer_than_the_settle_registers_at_once(monkeypatch):
    import kofin.service.main as main_module

    service = Service()
    service.syncplay = None
    calls = []
    clock = [100.0]

    class Monitor:
        def abortRequested(self):
            return False

        def waitForAbort(self, seconds=0):
            calls.append("wait")
            return False

    def replay():
        clock[0] += main_module.SESSION_SETTLE_SECONDS + 1

    monkeypatch.setattr(main_module.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(service, "_replay_pending_userdata", replay)
    monkeypatch.setattr(service, "_catch_up_after_reconnect", lambda: None)
    monkeypatch.setattr(service, "_register_capabilities", lambda: calls.append("caps"))
    monkeypatch.setattr(service, "_restore_additional_users", lambda: None)
    monkeypatch.setattr("xbmc.Monitor", Monitor)

    service._post_connect_pending.set()
    service._run_post_connect()

    assert calls == ["caps"]


# --- teardown must end, and must not lie about it ----------------------------


def test_a_transport_backoff_ends_when_the_teardown_starts(monkeypatch):
    """A retry's backoff held a stopping service for the rest of it, up to
    three seconds; the pause wakes on the generation's Event."""
    service = Service()
    monkeypatch.setattr(service, "abortRequested", lambda: False)
    threading.Timer(0.2, service._stopping.set).start()

    began = time.monotonic()
    assert service._pause_transport(5.0) is True
    assert time.monotonic() - began < 1.0


def test_a_transport_backoff_ends_when_kodi_stops_the_script(monkeypatch):
    """Kodi's stop sets no Event: the run loop reads the flag and only then
    starts the teardown, so the pause reads the flag itself."""
    service = Service()
    stopped = threading.Event()
    monkeypatch.setattr(service, "abortRequested", stopped.is_set)
    threading.Timer(0.2, stopped.set).start()

    began = time.monotonic()
    assert service._pause_transport(5.0) is True
    assert time.monotonic() - began < 1.0


def test_a_transport_backoff_with_no_stop_lasts_its_time(monkeypatch):
    service = Service()
    monkeypatch.setattr(service, "abortRequested", lambda: False)

    began = time.monotonic()
    assert service._pause_transport(0.3) is False
    assert 0.3 <= time.monotonic() - began < 1.0


def test_the_service_transports_wait_out_a_backoff_with_its_pause():
    service = Service()
    assert service.http._pause == service._pause_transport


def test_the_teardown_gives_up_on_a_stuck_library(monkeypatch):
    """Waiting on abortRequested alone never ends on an addon bounce — that
    flag means Kodi is shutting down. The wait has to have a deadline."""
    import kofin.service.main as main_module

    monkeypatch.setattr(main_module, "LIBRARY_JOIN_SECONDS", 10.0)
    service = Service()
    service.library = FakeLibrary(alive=True)
    monkeypatch.setattr(service, "abortRequested", lambda: False)

    assert service._join_library() is False  # reported, not pretended


def test_a_stuck_library_is_dumped_not_merely_reported(monkeypatch):
    """The deadline makes a stuck thread survivable without saying what stuck
    it, and the event is too rare to reproduce on demand. Both ends of the
    wait are written down so the log answers it after the fact."""
    import kofin.service.main as main_module

    dumps = []
    monkeypatch.setattr(main_module, "LIBRARY_JOIN_SECONDS", 10.0)
    monkeypatch.setattr(
        main_module.diag, "thread_dump", lambda reason: dumps.append(reason) or {}
    )
    service = Service()
    service.library = FakeLibrary(alive=True)
    monkeypatch.setattr(service, "abortRequested", lambda: False)

    assert service._join_library() is False
    assert len(dumps) == 2  # the first slow tick, and the deadline
    assert "5s" in dumps[0] and "deadline" in dumps[1]


def test_a_library_that_stops_in_time_is_never_dumped(monkeypatch):
    """sys._current_frames over every thread is not free, and a teardown that
    works is not an anomaly worth logging."""
    import kofin.service.main as main_module

    dumps = []
    monkeypatch.setattr(
        main_module.diag, "thread_dump", lambda reason: dumps.append(reason) or {}
    )

    class SlowButFinishing(FakeLibrary):
        def __init__(self):
            super().__init__(alive=True)

        def join(self, timeout=None):
            self._alive = False

    service = Service()
    service.library = SlowButFinishing()

    assert service._join_library() is True
    assert dumps == []


def _teardown_service(monkeypatch, tmp_path):
    """A service whose teardown reaches the shared-state writes."""
    monkeypatch.setattr(
        "xbmcvfs.translatePath", lambda path: str(tmp_path / "ipc.nonce")
    )
    service = Service()
    service.library = FakeLibrary()
    monkeypatch.setattr(service, "_stop_syncplay", lambda: None)
    monkeypatch.setattr(service, "_join_workers", lambda: None)
    return service


def test_a_teardown_clears_the_state_it_still_owns(monkeypatch, tmp_path):
    """The control for the superseded case below: a teardown that is still the
    current generation clears the lot."""
    service = _teardown_service(monkeypatch, tmp_path)
    state.set_online(True)

    service._shutdown()

    assert state.is_online() is False


def test_a_superseded_teardown_leaves_the_live_generation_its_state(
    monkeypatch, tmp_path
):
    """Kodi starts the replacement service before the old one has exited, and
    core.state is one set of window properties with no room for a generation.

    A predecessor's teardown that cleared PROP_ONLINE after the successor
    connected would refuse every route gated on state.is_online().
    """
    service = _teardown_service(monkeypatch, tmp_path)
    # What the successor's Service.__init__ does: mint its own nonce, connect,
    # publish. Everything below is now *its* state, not this service's.
    successor_nonce = ipc.rotate_nonce()
    assert successor_nonce != service._ipc_nonce
    state.set_online(True)

    service._shutdown()

    assert state.is_online() is True  # the successor's flag, left alone


def test_a_superseded_teardown_still_stops_its_own_threads(monkeypatch, tmp_path):
    """Skipping the shared properties must not become skipping the teardown:
    what actually ends this generation's threads is instance-scoped — the
    _stopping Event its transports read, and Library.stop_client."""
    service = _teardown_service(monkeypatch, tmp_path)
    library = service.library
    ipc.rotate_nonce()

    service._shutdown()

    assert service._stopping.is_set() is True
    assert library.stopped == 1  # stop_client reached the instance
    assert service.library is None


def test_the_transports_abort_is_the_generations_own(monkeypatch):
    """The abort is this generation's _stopping Event, which no later
    generation can lower, and the per-worker sessions read it too."""
    service = Service()
    abort = service.http._abort
    assert abort is not None and abort() is False

    service._stopping.set()
    assert abort() is True

    # the per-worker sessions the download pool and writers use, likewise
    assert service._new_api()._http._abort() is True


def test_the_transports_abort_hears_kodis_script_stop():
    """abortRequested() is the stop signal _stopping cannot cover: Kodi
    raises it and waits — an addon bounce, a profile switch, Kodi exiting —
    while _shutdown has not run yet, so the Event is still down. A ladder
    consulting only the Event would ride out its full budget past Kodi's
    five-second stop grace."""
    service = Service()
    assert service.http._abort() is False

    service.abortRequested = lambda: True  # type: ignore[method-assign]

    assert service._stopping.is_set() is False
    assert service.http._abort() is True
    assert service._new_api()._http._abort() is True


def test_connect_probes_on_the_probe_budget():
    """_connect runs on the service loop — the thread whose 1 s tick is also
    what notices stop requests — so its reachability check must be the
    single-attempt probe, never a default-budget call that holds the loop
    for the transport's full ladder."""
    from kofin.core.http import JellyfinError

    service = Service()
    calls = []

    class ProbeOnlyApi:
        def probe_info(self):
            calls.append(1)
            raise JellyfinError("down")

    service.api = ProbeOnlyApi()  # type: ignore[assignment]
    service._connect()

    assert calls == [1]
    assert service._online is False


class FakeDownloadManager:
    def __init__(self):
        self.removed_all = 0
        self.woken = 0
        self.started = 0
        self.stopped = 0
        self.submitted = []
        self.origins = []
        self.media_types = []
        self.requests = []
        self.cancelled = []
        self.removed = []

    def start(self):
        self.started += 1

    def stop(self):
        self.stopped += 1

    def submit(
        self, ids, origin="user", media_types=None, request_id="", request_name=""
    ):
        self.submitted.append(list(ids))
        self.origins.append(origin)
        self.media_types.append(list(media_types or []))
        self.requests.append((request_id, request_name))

    def cancel(self, item_id):
        self.cancelled.append(item_id)

    def remove(self, item_ids, subscription=False):
        self.removed.append(list(item_ids))

    def remove_all(self):
        self.removed_all += 1

    def wake(self):
        self.woken += 1


def test_download_manager_builds_only_when_enabled(monkeypatch):
    built = []

    class Recorder(FakeDownloadManager):
        def __init__(self, api_factory, refresh, stopping):
            super().__init__()
            built.append(self)

    monkeypatch.setattr("kofin.downloads.manager.DownloadManager", Recorder)

    service = Service()
    service._start_downloads()
    assert built == [] and service.downloads is None  # disabled: nothing built

    FakeAddon.store["downloadsEnabled"] = "true"
    service._start_downloads()
    assert len(built) == 1 and built[0].started == 1


def test_download_ipc_routes_to_the_manager_and_forgeries_do_not(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "xbmcvfs.translatePath", lambda path: str(tmp_path / "ipc.nonce")
    )
    FakeAddon.store["downloadsEnabled"] = "true"
    service = Service()
    manager = FakeDownloadManager()
    service.downloads = manager

    service.onNotification(
        ipc.SENDER, "Other.DownloadAdd", _signed(service, {"Ids": ["a", "b"]})
    )
    service.onNotification(
        ipc.SENDER, "Other.DownloadCancel", _signed(service, {"Id": "c"})
    )
    service.onNotification(
        ipc.SENDER, "Other.DownloadRemove", _signed(service, {"Ids": ["d", "e"]})
    )
    # A bare Id is still read: the automatic paths name one item, and so does
    # a plugin process left over from before an add-on update.
    service.onNotification(
        ipc.SENDER, "Other.DownloadRemove", _signed(service, {"Id": "f"})
    )
    assert manager.submitted == [["a", "b"]]
    assert manager.origins == ["user"]  # absent Origin is a user download
    assert manager.cancelled == ["c"] and manager.removed == [["d", "e"], ["f"]]

    service.onNotification(
        ipc.SENDER,
        "Other.DownloadAdd",
        _signed(service, {"Ids": ["e"], "Origin": "auto:s1"}),
    )
    service.onNotification(
        ipc.SENDER,
        "Other.DownloadAdd",
        _signed(service, {"Ids": ["f"], "Origin": "junk"}),
    )
    assert manager.origins[-2:] == ["auto:s1", "user"]  # junk coerces to user

    import json

    forged = json.dumps([{"Ids": ["evil"]}])  # kofin's name, no secret
    service.onNotification(ipc.SENDER, "Other.DownloadAdd", forged)
    assert manager.submitted == [["a", "b"], ["e"], ["f"]]


def test_download_add_pairs_types_with_ids_and_survives_gaps(monkeypatch, tmp_path):
    """The Types list rides along positionally; a blank id must not shift it."""
    monkeypatch.setattr(
        "xbmcvfs.translatePath", lambda path: str(tmp_path / "ipc.nonce")
    )
    FakeAddon.store["downloadsEnabled"] = "true"
    service = Service()
    manager = FakeDownloadManager()
    service.downloads = manager

    service.onNotification(
        ipc.SENDER,
        "Other.DownloadAdd",
        _signed(
            service,
            {"Ids": ["a", "", "c"], "Types": ["Movie", "Episode", "Audio"]},
        ),
    )
    assert manager.submitted == [["a", "c"]]
    # "c" keeps Audio, not Episode: the pairing happens before the blank is
    # dropped, so the survivors carry their own types.
    assert manager.media_types == [["Movie", "Audio"]]

    # A short list leaves the rest unknown rather than mislabelling them.
    service.onNotification(
        ipc.SENDER,
        "Other.DownloadAdd",
        _signed(service, {"Ids": ["d", "e"], "Types": ["Movie"]}),
    )
    assert manager.media_types[-1] == ["Movie", ""]


def test_shutdown_stops_the_download_manager(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "xbmcvfs.translatePath", lambda path: str(tmp_path / "ipc.nonce")
    )
    service = Service()
    manager = FakeDownloadManager()
    service.downloads = manager

    service._shutdown()

    assert manager.stopped == 1 and service.downloads is None


# --- honest online flag and offline replay -----------------------------------


def test_a_dropped_socket_asks_a_question_not_a_verdict(monkeypatch, tmp_path):
    """The flag gates real behaviour — the play route, downloads and SyncPlay
    read it — so a blinking socket is a question for the probe, not a
    verdict."""
    monkeypatch.setattr(
        "xbmcvfs.translatePath", lambda path: str(tmp_path / "ipc.nonce")
    )
    service = Service()
    service._online = True
    state.set_online(True)

    class AliveApi:
        def probe_info(self):
            return {"ServerName": "still here"}

    service.api = AliveApi()
    service._on_ws_disconnected()
    assert service._verify_online is True

    service._tick()
    assert service._online is True and state.is_online() is True


def test_a_confirmed_outage_lowers_the_flag(monkeypatch, tmp_path):
    from kofin.core.http import ServerUnreachable

    monkeypatch.setattr(
        "xbmcvfs.translatePath", lambda path: str(tmp_path / "ipc.nonce")
    )
    service = Service()
    service._online = True
    state.set_online(True)

    class DeadApi:
        def probe_info(self):
            raise ServerUnreachable("gone")

    service.api = DeadApi()
    service._on_ws_disconnected()
    service._verify_connection()

    assert service._online is False and state.is_online() is False


def test_a_live_socket_raises_the_flag(monkeypatch, tmp_path):
    """The websocket reconnects itself, so its open is a raising edge in its
    own right — otherwise the flag would wait for the connect loop."""
    monkeypatch.setattr(
        "xbmcvfs.translatePath", lambda path: str(tmp_path / "ipc.nonce")
    )
    service = Service()
    state.set_online(False)
    monkeypatch.setattr(service, "_connection_toast", lambda *a, **k: None)
    # The callback also spawns the post-connect worker, which would go on to
    # talk to a server that is not there for the rest of the session.
    monkeypatch.setattr(service, "_run_post_connect", lambda: None)

    service._on_ws_connected()

    assert service._online is True and state.is_online() is True


def test_a_lowered_flag_is_raised_again_under_a_live_connection(monkeypatch, tmp_path):
    """_connect publishes the flag on the offline->online edge only, so when
    something else clears it while this generation stays online (an older
    build's teardown, say), the tick re-asserts it.
    """
    monkeypatch.setattr(
        "xbmcvfs.translatePath", lambda path: str(tmp_path / "ipc.nonce")
    )
    service = Service()
    service._online = True
    state.set_online(True)
    monkeypatch.setattr(service, "_recover_threads", lambda: None)
    # Exactly what a superseded generation's state.clear_all() leaves behind:
    # absent, which reads as offline everywhere.
    FakeWindow.store.clear()
    assert state.is_online() is False

    service._tick()

    assert state.is_online() is True


def test_an_already_raised_flag_is_not_rewritten(monkeypatch, tmp_path):
    """The tick runs once a second for the life of the service, so the heal is
    conditional: an unconditional write would log a repair on every tick and
    bury the one line that says the flag was actually clobbered."""
    monkeypatch.setattr(
        "xbmcvfs.translatePath", lambda path: str(tmp_path / "ipc.nonce")
    )
    service = Service()
    service._online = True
    state.set_online(True)
    monkeypatch.setattr(service, "_recover_threads", lambda: None)
    writes = []
    monkeypatch.setattr(state, "set_online", lambda online: writes.append(online))

    service._tick()

    assert writes == []


def test_reconnecting_does_not_build_a_second_websocket(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "xbmcvfs.translatePath", lambda path: str(tmp_path / "ipc.nonce")
    )
    service = Service()
    built = []
    monkeypatch.setattr(service, "_start_websocket", lambda: built.append(1))
    monkeypatch.setattr(service, "_start_syncplay", lambda: None)
    monkeypatch.setattr(service, "_start_library", lambda: None)
    monkeypatch.setattr(service, "_start_downloads", lambda: None)
    monkeypatch.setattr(service, "_start_backdrop", lambda force=False: None)
    service.api = type("A", (), {"probe_info": lambda self: {}})()

    service._connect()
    service._go_offline()
    service.ws = _FakeWs(alive=True)  # the previous client is still retrying
    service._connect()

    assert built == [1]


def test_reconnecting_rebuilds_a_websocket_whose_thread_died(monkeypatch, tmp_path):
    """A client whose thread has ended still fills the slot; read as "one is
    already running", the reconnect would come back with no websocket at
    all."""
    monkeypatch.setattr(
        "xbmcvfs.translatePath", lambda path: str(tmp_path / "ipc.nonce")
    )
    service = Service()
    built = []
    monkeypatch.setattr(service, "_start_websocket", lambda: built.append(1))
    monkeypatch.setattr(service, "_start_syncplay", lambda: None)
    monkeypatch.setattr(service, "_start_library", lambda: None)
    monkeypatch.setattr(service, "_start_downloads", lambda: None)
    monkeypatch.setattr(service, "_start_backdrop", lambda force=False: None)
    service.api = type("A", (), {"probe_info": lambda self: {}})()

    service._connect()
    service._go_offline()
    dead = _FakeWs(alive=False)
    service.ws = dead
    service._connect()

    assert built == [1, 1]
    assert dead.stopped == 1


def test_replay_sends_the_resolved_payload_before_the_catch_up(monkeypatch, tmp_path):
    monkeypatch.setattr("xbmcvfs.translatePath", lambda path: str(tmp_path))
    from kofin.downloads import pending
    from kofin.sync import private as sync_db

    sync_db.reset_overrides()
    sync_db.set_path_override("kofin", str(tmp_path / "kofin.db"))
    try:
        pending.enqueue("i1", "episode", played=True, snapshot={"LastPlayedDate": "T1"})
        service = Service()
        sent = []

        class ReplayApi:
            def item(self, item_id):
                return {"UserData": {"LastPlayedDate": "T1"}}

            def update_user_data(self, item_id, payload):
                sent.append((item_id, payload))

        service.api = ReplayApi()
        service._replay_pending_userdata()

        assert sent == [("i1", {"Played": True, "PlaybackPositionTicks": 0})]
        assert pending.rows() == []  # settled, not replayed forever
    finally:
        sync_db.reset_overrides()


def test_a_failed_replay_keeps_the_row_for_next_time(monkeypatch, tmp_path):
    monkeypatch.setattr("xbmcvfs.translatePath", lambda path: str(tmp_path))
    from kofin.core.http import ServerUnreachable
    from kofin.downloads import pending
    from kofin.sync import private as sync_db

    sync_db.reset_overrides()
    sync_db.set_path_override("kofin", str(tmp_path / "kofin.db"))
    try:
        pending.enqueue("i1", played=True)
        service = Service()

        class DeadApi:
            def item(self, item_id):
                raise ServerUnreachable("gone")

        service.api = DeadApi()
        service._replay_pending_userdata()

        (row,) = pending.rows()
        assert row.attempts == 1
    finally:
        sync_db.reset_overrides()


def test_a_replay_of_an_item_the_server_lost_is_dropped_and_the_rest_sent(
    monkeypatch, tmp_path
):
    """A 404 is the item's, not the server's: its row leaves and the rows
    behind it are replayed in the same pass."""
    monkeypatch.setattr("xbmcvfs.translatePath", lambda path: str(tmp_path))
    from kofin.core.http import HttpError
    from kofin.downloads import pending
    from kofin.sync import private as sync_db

    sync_db.reset_overrides()
    sync_db.set_path_override("kofin", str(tmp_path / "kofin.db"))
    try:
        pending.enqueue("gone", played=True)
        pending.enqueue("kept", played=True)
        service = Service()
        sent = []

        class LostOneApi:
            def item(self, item_id):
                if item_id == "gone":
                    raise HttpError(404, "Not Found")
                return {"UserData": {}}

            def update_user_data(self, item_id, payload):
                sent.append(item_id)

        service.api = LostOneApi()
        service._replay_pending_userdata()

        assert sent == ["kept"]
        assert pending.rows() == []
    finally:
        sync_db.reset_overrides()


def test_a_keep_in_sync_request_with_nothing_synced_goes_to_the_download_manager(
    monkeypatch,
):
    service = Service()
    service.library = None
    monkeypatch.setattr(service, "_start_library", lambda: None)
    seen = []

    class Downloads:
        def reconcile_subscriptions(self, playlist_id=""):
            seen.append(playlist_id)

    monkeypatch.setattr(service, "_downloads_for", lambda name: Downloads())

    service._ipc_library_command("SyncPlaylists", {"Id": "p1"})
    service._ipc_library_command("SyncPlaylists", {})

    assert seen == ["p1", ""]


def test_shutdown_closes_the_dialogs_the_service_has_open(monkeypatch):
    service = Service()
    builtins = []
    monkeypatch.setattr("xbmc.executebuiltin", lambda command: builtins.append(command))
    with service.modal("yesnodialog"):
        with service.modal("selectdialog"):
            service._close_dialogs()
    service._close_dialogs()  # nothing open: nothing closed

    assert sorted(builtins) == [
        "Dialog.Close(selectdialog,true)",
        "Dialog.Close(yesnodialog,true)",
    ]


def test_a_dialog_asked_for_once_the_service_is_stopping_never_opens():
    """The teardown closes the dialogs on its list once: one that opened after
    it took the list would stay up with nothing to close it."""
    service = Service()
    service._stopping.set()
    opened = []

    with pytest.raises(DialogRefused):
        with service.modal("selectdialog"):
            opened.append("selectdialog")

    assert opened == []
    assert service._dialogs == {}


def test_the_teardown_refuses_dialogs_before_it_lists_the_open_ones(monkeypatch):
    service = Service()
    refusing = []
    monkeypatch.setattr(
        service, "_close_dialogs", lambda: refusing.append(service._stopping.is_set())
    )

    service._shutdown()

    assert refusing and all(refusing)


def test_a_dialog_still_open_is_closed_again(monkeypatch):
    """A dialog admitted just before the teardown's close can open after it,
    where the close finds nothing: the close goes once more."""
    from kofin.service import main as main_module

    monkeypatch.setattr(main_module, "DIALOG_RECLOSE_SECONDS", 0.05)
    service = Service()
    builtins = []
    monkeypatch.setattr("xbmc.executebuiltin", lambda command: builtins.append(command))

    with service.modal("selectdialog"):
        closed_at = time.monotonic()
        service._close_dialogs()
        service._close_dialogs_again(closed_at)

    assert builtins == ["Dialog.Close(selectdialog,true)"] * 2


def test_the_second_close_waits_only_while_a_dialog_is_open(monkeypatch):
    """The wait ends as the last dialog returns, and nothing is closed twice."""
    from kofin.service import main as main_module

    monkeypatch.setattr(main_module, "DIALOG_RECLOSE_SECONDS", 5.0)
    service = Service()
    builtins = []
    monkeypatch.setattr("xbmc.executebuiltin", lambda command: builtins.append(command))
    opened = threading.Event()

    def dialog():
        with service.modal("selectdialog"):
            opened.set()
            time.sleep(0.1)

    worker = threading.Thread(target=dialog)
    worker.start()
    assert opened.wait(5)
    closed_at = time.monotonic()
    service._close_dialogs()
    service._close_dialogs_again(closed_at)
    took = time.monotonic() - closed_at
    worker.join(5)

    assert builtins == ["Dialog.Close(selectdialog,true)"]
    assert took < 2.0


def test_the_teardown_closes_again_before_it_joins_the_dialog_workers(monkeypatch):
    service = Service()
    order = []
    monkeypatch.setattr(
        service, "_close_dialogs_again", lambda closed_at: order.append("again")
    )
    monkeypatch.setattr(service, "_join_workers", lambda: order.append("join"))

    service._shutdown()

    assert order == ["again", "join"]


def test_nothing_starts_once_the_service_is_stopping(monkeypatch):
    service = Service()
    service._stopping.set()
    service._api_interfaces = True
    service._start_library()
    service._start_downloads()
    service._start_syncplay()
    service._start_backdrop()

    assert service.library is None and service.downloads is None
    assert service.syncplay is None and service._backdrop is None


def test_a_refused_session_is_announced_once_with_the_way_back_in(monkeypatch):
    """The websocket's 403 is the one sure sign of a revoked session: one
    toast naming the Account tab, one Library status line, no repeat."""
    service = Service()
    toasts, written = [], []
    monkeypatch.setattr(
        service,
        "_connection_toast",
        lambda sid, *a, level=None: toasts.append((sid, level)),
    )
    monkeypatch.setattr(
        "kofin.sync.backends.api.status.write",
        lambda state, listing=(), namespace="", earlier=False: written.append(
            (state, namespace)
        ),
    )
    monkeypatch.setattr("kofin.core.settings.localized", lambda sid: "S%d" % sid)
    service.credentials.server_id = "srv"
    service.credentials.user_id = "usr"

    service._on_session_rejected()
    service._on_session_rejected()

    assert toasts == [(30022, "error")]
    assert len(written) == 1 and written[0][0] == "S30022" and written[0][1]


def test_a_cold_boot_away_from_the_server_states_the_outage(monkeypatch, tmp_path):
    """A device booted away from the server was never online, so _go_offline
    never runs and the flag would stay absent — which every user-facing
    refusal reads as "not known yet" and answers by waiting for the
    transport."""
    from kofin.core.http import ServerUnreachable

    monkeypatch.setattr(
        "xbmcvfs.translatePath", lambda path: str(tmp_path / "ipc.nonce")
    )
    service = Service()
    service.api = type(
        "Dead",
        (),
        {
            "probe_info": lambda self: (_ for _ in ()).throw(
                ServerUnreachable("no route")
            )
        },
    )()

    service._connect()

    assert state.is_offline() is True
    assert state.is_online() is False


# --- rebuilding threads that died on their own -------------------------------


class _FakeWs:
    def __init__(self, alive=False):
        self._alive = alive
        self.stopped = 0

    def is_alive(self):
        return self._alive

    def stop(self):
        self.stopped += 1


def test_a_live_library_is_left_alone():
    service = Service()
    live = FakeLibrary(alive=True)
    service.library = live

    service._reap_library()

    assert service.library is live
    assert live.stopped == 0


def test_a_dead_library_slot_is_cleared_for_a_rebuild():
    """The slot outlives the thread: a restart guarded on the slot rather
    than the thread would leave a reconnect with no sync manager at all."""
    service = Service()
    service.library = FakeLibrary(alive=False)

    service._reap_library()

    assert service.library is None


def test_a_dead_library_with_workers_in_flight_is_not_rebuilt_yet():
    """The slot stays until the workers are done; _reap_library says why."""
    service = Service()
    corpse = FakeLibrary(alive=False, workers=True)
    service.library = corpse

    service._reap_library()

    assert service.library is corpse
    assert corpse.stopped == 1  # told to stop, just not replaced yet


def test_a_dead_websocket_is_stopped_before_the_slot_is_cleared():
    """The thread can die with the socket still open — an upstream raise out
    of run_forever does exactly that — and the client object is the only
    remaining handle on the descriptor."""
    service = Service()
    client = _FakeWs(alive=False)
    service.ws = client

    service._reap_websocket()

    assert service.ws is None
    assert client.stopped == 1


def test_a_live_websocket_is_left_alone():
    service = Service()
    live = _FakeWs(alive=True)
    service.ws = live

    service._reap_websocket()

    assert service.ws is live
    assert live.stopped == 0


def test_threads_that_die_while_online_are_rebuilt(monkeypatch):
    """_connect is the only other rebuild path and it runs only on the
    offline→online edge, so a thread that dies while the server stays
    reachable would otherwise stay dead until Kodi restarts."""
    service = Service()
    service._online = True
    service.ws = _FakeWs(alive=False)
    service.library = FakeLibrary(alive=False)

    built = []
    monkeypatch.setattr(service, "_start_websocket", lambda: built.append("ws"))
    monkeypatch.setattr(service, "_start_library", lambda: built.append("library"))

    service._recover_threads()

    assert built == ["ws", "library"]
    assert service.ws is None  # reaped; the fake _start_websocket fills no slot


def test_recovery_does_nothing_while_both_threads_live(monkeypatch):
    service = Service()
    service._online = True
    service.ws = _FakeWs(alive=True)
    service.library = FakeLibrary(alive=True)

    built = []
    monkeypatch.setattr(service, "_start_websocket", lambda: built.append("ws"))
    monkeypatch.setattr(service, "_start_library", lambda: built.append("library"))

    service._recover_threads()

    assert built == []


# --- the service loop itself -------------------------------------------------


def test_run_shuts_down_cleanly_when_kodi_aborts_at_once(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "xbmcvfs.translatePath", lambda path: str(tmp_path / "ipc.nonce")
    )
    service = Service()
    library = FakeLibrary()
    service.library = library
    monkeypatch.setattr(service, "abortRequested", lambda: True)
    monkeypatch.setattr(service, "_stop_syncplay", lambda: None)

    assert service.run() is False  # an abort is not a restart request

    assert service._stopping.is_set() is True
    assert library.stopped == 1
    assert service.library is None


def _started_service(monkeypatch, tmp_path, probe):
    """A logged-in service whose every start is recorded, with ``probe`` as
    the server's answer."""
    monkeypatch.setattr(
        "xbmcvfs.translatePath", lambda path: str(tmp_path / "ipc.nonce")
    )
    service = Service()
    service.credentials.is_logged_in = True
    order = []

    def probe_info(self):
        order.append("probe")
        return probe()

    service.api = type("A", (), {"probe_info": probe_info})()
    for name in ("syncplay", "websocket", "followers"):
        monkeypatch.setattr(
            service, "_start_" + name, lambda name=name: order.append(name)
        )
    monkeypatch.setattr(service, "_settle_left_tempo", lambda: order.append("tempo"))
    monkeypatch.setattr(
        service, "_prepare_api_backend", lambda: order.append("prepare")
    )
    monkeypatch.setattr(service, "_stop_syncplay", lambda: None)
    return service, order


def _run_ticks(service, monkeypatch, ticks):
    """Run the service for the early tick and ``ticks`` ticks of its loop."""
    left = [ticks]

    def wait(timeout=None):
        left[0] -= 1
        return left[0] <= 0

    monkeypatch.setattr(service, "abortRequested", lambda: False)
    monkeypatch.setattr(service, "waitForAbort", wait)
    assert service.run() is False


def test_the_server_is_asked_before_the_backend_is_prepared(monkeypatch, tmp_path):
    """The probe, SyncPlay and the websocket read nothing the preparation
    makes, and the preparation is seconds on a slow device at Kodi's start.
    What a connection starts that does read it follows the preparation."""
    service, order = _started_service(monkeypatch, tmp_path, lambda: {})

    _run_ticks(service, monkeypatch, 1)

    assert order == ["probe", "syncplay", "websocket", "tempo", "prepare", "followers"]


def test_a_server_that_does_not_answer_the_first_probe_still_gets_a_prepared_backend(
    monkeypatch, tmp_path
):
    """Pending native work is applied with no server, so the preparation
    never waits for one: a failed probe goes to the backoff and the start
    carries on."""
    from kofin.core.http import ServerUnreachable

    def refuse():
        raise ServerUnreachable("no route")

    service, order = _started_service(monkeypatch, tmp_path, refuse)

    _run_ticks(service, monkeypatch, 2)

    assert order == ["probe", "tempo", "prepare"]


def test_a_later_connection_starts_its_followers_in_the_same_tick(
    monkeypatch, tmp_path
):
    service, order = _started_service(monkeypatch, tmp_path, lambda: {})
    service._backend_prepared = True

    service._tick()
    service._tick()

    assert order == ["probe", "syncplay", "websocket", "followers"]


def test_followers_owed_to_a_server_that_went_away_wait_for_it(monkeypatch, tmp_path):
    """The library entries are asked of the server: with the server gone
    between the probe and the end of the preparation, they are started by the
    connection that follows."""
    from kofin.core.http import ServerUnreachable

    answers = [True]

    def probe():
        if not answers[0]:
            raise ServerUnreachable("no route")
        return {}

    service, order = _started_service(monkeypatch, tmp_path, probe)
    monkeypatch.setattr(service, "_recover_threads", lambda: None)

    service._tick()  # the start's probe, ahead of the preparation
    answers[0] = False
    service._go_offline()
    service._backend_prepared = True
    service._tick()

    assert "followers" not in order

    answers[0] = True
    monkeypatch.setattr(service._backoff, "due", lambda now: True)
    service._tick()

    assert order[-1] == "followers" and order.count("followers") == 1


def test_a_start_kodi_aborts_at_once_asks_the_server_nothing(monkeypatch, tmp_path):
    service, order = _started_service(monkeypatch, tmp_path, lambda: {})
    monkeypatch.setattr(service, "abortRequested", lambda: True)

    assert service.run() is False

    assert "probe" not in order


def test_a_tick_that_raises_does_not_end_the_service(monkeypatch, tmp_path):
    """Kodi starts a service script once, so the start outlives the failing
    tick it makes ahead of the preparation, and the loop a failing tick of
    its own: the next tick runs."""
    monkeypatch.setattr(
        "xbmcvfs.translatePath", lambda path: str(tmp_path / "ipc.nonce")
    )
    service = Service()
    monkeypatch.setattr(service, "_stop_syncplay", lambda: None)
    monkeypatch.setattr(service, "_prepare_api_backend", lambda: None)
    ticks = []

    def tick():
        ticks.append(1)
        raise ValueError("Expecting value: line 1 column 1 (char 0)")

    monkeypatch.setattr(service, "_tick", tick)
    aborts = iter([False, False, False])
    monkeypatch.setattr(service, "abortRequested", lambda: next(aborts, True))
    waits = iter([False, True])
    monkeypatch.setattr(service, "waitForAbort", lambda timeout=None: next(waits))

    assert service.run() is False

    assert ticks == [1, 1, 1]
    assert service._stopping.is_set() is True


def test_a_connect_that_raises_outside_the_taxonomy_waits_out_the_backoff(
    monkeypatch, tmp_path
):
    """Offline, a tick that raises is a failed connection attempt: the next
    one waits for the backoff instead of probing on every tick."""
    monkeypatch.setattr(
        "xbmcvfs.translatePath", lambda path: str(tmp_path / "ipc.nonce")
    )
    service = Service()
    service.credentials.is_logged_in = True
    probes = []

    def probe(self):
        probes.append(1)
        raise UnicodeEncodeError("latin-1", "Гостиная", 0, 1, "not Latin-1")

    service.api = type("A", (), {"probe_info": probe})()

    service._guarded_tick()
    service._guarded_tick()

    assert probes == [1]
    assert service._backoff.due(time.time()) is False
    assert state.is_offline() is True


def test_the_same_failure_on_the_next_attempt_is_logged_once(monkeypatch, tmp_path):
    """The ticks between two attempts raise nothing; the second attempt's
    identical failure is a debug line, not a second traceback."""
    from kofin.service import main

    monkeypatch.setattr(
        "xbmcvfs.translatePath", lambda path: str(tmp_path / "ipc.nonce")
    )
    service = Service()
    service.credentials.is_logged_in = True
    tracebacks = []
    monkeypatch.setattr(main.LOG, "exception", lambda *a: tracebacks.append(a))

    def probe(self):
        raise UnicodeEncodeError("latin-1", "Гостиная", 0, 1, "not Latin-1")

    service.api = type("A", (), {"probe_info": probe})()

    service._guarded_tick()  # the attempt fails
    service._guarded_tick()  # backoff pending: no attempt, nothing raised
    monkeypatch.setattr(service._backoff, "due", lambda now: True)
    service._guarded_tick()  # the next attempt fails the same way

    assert len(tracebacks) == 1


def test_join_workers_joins_what_ran_and_skips_the_empty_slots():
    service = Service()
    done = threading.Event()
    worker = threading.Thread(target=done.set, name="kofin-backdrop")
    worker.start()
    service._backdrop = worker

    service._join_workers()  # joins the finished worker, skips the Nones

    assert done.is_set()
    assert not worker.is_alive()


# ---------------------------------------------------------------------------
# The two dispatch tables. Their values are method *names* — a string
# mypy cannot check — so the first test is the one that turns a typo in a
# rarely-hit arm into a unit failure instead of an AttributeError the day
# that message arrives. The rest drive every arm no other test names.
# ---------------------------------------------------------------------------


def test_dispatch_tables_name_defined_methods():
    for table in (Service._KODI_HANDLERS, Service._IPC_HANDLERS):
        for key, name in table.items():
            assert callable(getattr(Service, name, None)), (key, name)
    # Every guarded library command routes through the one handler.
    from kofin.service.main import LIBRARY_COMMANDS

    for command in LIBRARY_COMMANDS:
        assert Service._IPC_HANDLERS[command] == "_ipc_library_command"


def test_player_stop_wakes_a_paused_download_pool():
    service = Service()
    service.onNotification("xbmc", "Player.OnStop", "{}")  # no manager: ignored
    manager = FakeDownloadManager()
    service.downloads = manager
    service.onNotification("xbmc", "Player.OnStop", "{}")
    assert manager.woken == 1


def test_attach_subtitle_ipc_reaches_the_player_with_an_int_index(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(
        "xbmcvfs.translatePath", lambda path: str(tmp_path / "ipc.nonce")
    )
    service = Service()
    fetched = []
    service.player = type(
        "P", (), {"fetch_subtitle": lambda self, i: fetched.append(i)}
    )()
    service.onNotification(
        ipc.SENDER, "Other.AttachSubtitle", _signed(service, {"Index": "3"})
    )
    assert fetched == [3]
    # A message without a usable index is logged and dropped, not raised.
    service.onNotification(ipc.SENDER, "Other.AttachSubtitle", _signed(service, {}))
    service.onNotification(
        ipc.SENDER, "Other.AttachSubtitle", _signed(service, {"Index": "x"})
    )
    assert fetched == [3]


def test_download_remove_all_ipc_routes_to_the_manager(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "xbmcvfs.translatePath", lambda path: str(tmp_path / "ipc.nonce")
    )
    FakeAddon.store["downloadsEnabled"] = "true"
    service = Service()
    manager = FakeDownloadManager()
    service.downloads = manager
    service.onNotification(ipc.SENDER, "Other.DownloadRemoveAll", _signed(service))
    assert manager.removed_all == 1


# --- the public provider contract routing ------------------------------------


class ContractRecorder:
    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        def record(*args):
            self.calls.append((name,) + args)

        return record


def test_a_foreign_sender_reaches_the_contract_arm(monkeypatch, tmp_path):
    import json

    monkeypatch.setattr(
        "xbmcvfs.translatePath", lambda path: str(tmp_path / "ipc.nonce")
    )
    service = Service()
    recorder = ContractRecorder()
    service.syncplay = recorder

    service.onNotification(
        "plugin.video.example",
        "Other.SyncProvider.Claim",
        json.dumps({"v": 1, "provider": "example", "key": "k1"}),
    )

    assert recorder.calls == [
        (
            "on_foreign_claim",
            {"Id": "k1", "Provider": "example", "PlayMethod": "DirectPlay"},
        )
    ]


def test_a_malformed_contract_payload_never_reaches_the_manager(monkeypatch, tmp_path):
    import json

    monkeypatch.setattr(
        "xbmcvfs.translatePath", lambda path: str(tmp_path / "ipc.nonce")
    )
    service = Service()
    recorder = ContractRecorder()
    service.syncplay = recorder

    service.onNotification("plugin.video.example", "Other.SyncProvider.Claim", "{bad")
    service.onNotification(
        "plugin.video.example",
        "Other.SyncProvider.Claim",
        json.dumps({"v": 99, "provider": "example", "key": "k1"}),
    )
    service.onNotification(
        "plugin.video.example", "Other.SomethingElse", json.dumps({"v": 1})
    )

    assert recorder.calls == []


def test_kofins_own_sender_never_reaches_the_contract_arm(monkeypatch, tmp_path):
    """The contract arm exists for foreign senders only: a kofin-sender
    message goes through the IPC gate, where contract names are in no
    table and land nowhere."""
    import json

    monkeypatch.setattr(
        "xbmcvfs.translatePath", lambda path: str(tmp_path / "ipc.nonce")
    )
    service = Service()
    recorder = ContractRecorder()
    service.syncplay = recorder

    service.onNotification(
        ipc.SENDER,
        "Other.SyncProvider.Claim",
        json.dumps({"v": 1, "provider": "example", "key": "k1"}),
    )

    assert recorder.calls == []


def test_start_queue_ipc_starts_the_music_playlist_after_a_moment(monkeypatch):
    """Play all's request is answered once the plugin script that sent it has
    ended, so Kodi resolves the first track in the interpreter it keeps
    warm rather than in a cold one (ipc.START_QUEUE)."""
    import threading

    import xbmc

    from kofin.service import main

    service = Service()
    calls = []
    started = threading.Event()

    def call(method, params=None):
        calls.append((method, params))
        started.set()
        return "OK"

    class Queue:
        sizes = iter([0, 1, 2])

        def __init__(self, kind):
            assert kind == xbmc.PLAYLIST_MUSIC

        def size(self):
            return next(Queue.sizes, 2)

    monkeypatch.setattr(main.kodirpc, "call", call)
    monkeypatch.setattr(main.xbmc, "PlayList", Queue)
    monkeypatch.setattr(main, "QUEUE_START_DELAY", 0.05)
    # Sent before the plugin adds the tracks: started once they are there.
    service.onNotification(ipc.SENDER, "Other.StartQueue", '[{"Count": 2}]')
    assert calls == []  # not on the notification thread
    assert started.wait(timeout=2)
    assert calls == [
        ("Player.Open", {"item": {"playlistid": xbmc.PLAYLIST_MUSIC, "position": 0}})
    ]


def test_a_stopping_service_starts_no_queue(monkeypatch):
    from kofin.service import main

    service = Service()
    calls = []
    monkeypatch.setattr(main.kodirpc, "call", lambda *a: calls.append(a))
    service._stopping.set()
    service._start_queue(0)
    assert calls == []


def test_a_queue_that_never_fills_is_started_after_the_timeout(monkeypatch):
    import xbmc

    from kofin.service import main

    service = Service()
    calls = []
    monkeypatch.setattr(
        main.kodirpc, "call", lambda method, params=None: calls.append(method)
    )

    class Queue:
        def __init__(self, kind):
            pass

        def size(self):
            return 1

    monkeypatch.setattr(main.xbmc, "PlayList", Queue)
    monkeypatch.setattr(main, "QUEUE_FILL_TIMEOUT", 0.1)
    monkeypatch.setattr(main, "QUEUE_START_DELAY", 0.0)
    service._start_queue(5)
    assert calls == ["Player.Open"]
    assert xbmc.PLAYLIST_MUSIC == 0


def test_only_the_newest_play_all_starts_the_queue(monkeypatch):
    """A first request still waiting for its 230 tracks must not open the
    queue a second Play all of a shorter album has taken over."""
    import threading

    from kofin.core import state
    from kofin.service import main
    from tests.unit.fakes import FakeWindow

    FakeWindow.store = {}
    monkeypatch.setattr("xbmcgui.Window", FakeWindow)
    service = Service()
    opened = []
    done = threading.Event()

    def call(method, params=None):
        opened.append(method)
        done.set()
        return "OK"

    class Queue:
        def __init__(self, kind):
            pass

        def size(self):
            return 3

    monkeypatch.setattr(main.kodirpc, "call", call)
    monkeypatch.setattr(main.xbmc, "PlayList", Queue)
    monkeypatch.setattr(main, "QUEUE_START_DELAY", 0.05)
    monkeypatch.setattr(main, "QUEUE_FILL_TIMEOUT", 0.3)
    first = state.take_queue()
    service.onNotification(
        ipc.SENDER, "Other.StartQueue", '[{"Count": 230, "Owner": "%s"}]' % first
    )
    second = state.take_queue()
    service.onNotification(
        ipc.SENDER, "Other.StartQueue", '[{"Count": 3, "Owner": "%s"}]' % second
    )
    assert done.wait(timeout=2)
    import time

    time.sleep(0.5)  # past the first request's timeout
    assert opened == ["Player.Open"]
