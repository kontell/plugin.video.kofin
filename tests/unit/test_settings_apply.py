"""Library picker round-trip and the settings diff engine's add/remove
dispatch against a fake library manager."""

import threading
from contextlib import contextmanager

import pytest

from kofin.plugin import librarypicker
from kofin.plugin.router import Request
from kofin.service.ports import DialogRefused
from kofin.service.settings_apply import SettingsApplier
from kofin.sync import private as sync_db
from tests.unit.fakes import FakeAddon, FakeWindow


class FakeDialog:
    multiselect_result = None
    yesno_result = True
    calls = []

    def multiselect(self, heading, options, preselect=None):
        FakeDialog.calls.append(("multiselect", heading, list(options), preselect))
        return FakeDialog.multiselect_result

    def yesno(self, heading, message):
        FakeDialog.calls.append(("yesno", heading, message))
        return FakeDialog.yesno_result

    def notification(self, *args, **kwargs):
        FakeDialog.calls.append(("notification", args))


class FakeLibraryManager:
    def __init__(self):
        self.commands = []

    def enqueue_command(self, command, data=None):
        self.commands.append((command, data))


class FakeService:
    def __init__(self):
        self._online = True
        self._restart_requested = False
        self._stopping = threading.Event()
        self.dialogs = []
        self.library = FakeLibraryManager()
        self.reregistered = 0
        self.backdrop_refreshes = []
        self.downloads_events = []
        self.syncplay_events = []

    def _start_library(self):
        pass

    def _start_backdrop(self, force=False):
        self.backdrop_refreshes.append(force)

    def _start_downloads(self):
        self.downloads_events.append("start")

    def _stop_downloads(self):
        self.downloads_events.append("stop")

    def _start_syncplay(self):
        self.syncplay_events.append("start")

    def _stop_syncplay(self):
        self.syncplay_events.append("stop")

    def _on_ws_connected(self):
        self.reregistered += 1

    @contextmanager
    def modal(self, kind):
        self.dialogs.append(kind)
        yield


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    # deviceId stands in for a real installation: Credentials.load generates it
    # on first use and never clears it, which is what makes it usable as the
    # settings-load canary in _is_spurious_clear.
    FakeAddon.store = {"deviceId": "dev-1"}
    FakeWindow.store = {}
    FakeDialog.calls = []
    FakeDialog.multiselect_result = None
    FakeDialog.yesno_result = True
    monkeypatch.setattr("xbmcaddon.Addon", FakeAddon)
    monkeypatch.setattr("xbmcgui.Window", FakeWindow)
    monkeypatch.setattr("xbmcgui.Dialog", FakeDialog)
    monkeypatch.setattr("xbmcvfs.exists", lambda p: True)
    monkeypatch.setattr("xbmcvfs.translatePath", lambda p: str(tmp_path))
    # Real strings carry a %s placeholder; the FakeAddon fallback does not.
    monkeypatch.setattr(
        "kofin.core.settings.localized", lambda sid: "string-%d %%s" % sid
    )

    sync_db.reset_overrides()
    sync_db.set_path_override("kofin", str(tmp_path / "kofin.db"))
    yield
    sync_db.reset_overrides()


def seed_views(*views):
    with sync_db.Database("kofin") as opened:
        opened.cursor.executemany("INSERT OR REPLACE INTO view VALUES (?,?,?)", views)


def seed_whitelist(*entries):
    sync = sync_db.get_sync()
    sync["Whitelist"] = list(entries)
    sync_db.save_sync(sync)


# --- picker ------------------------------------------------------------------


VIEWS = [
    {"Id": "v-movies", "Name": "Movies", "CollectionType": "movies"},
    {"Id": "v-live", "Name": "Live TV", "CollectionType": "livetv"},
    {"Id": "v-shows", "Name": "Shows", "CollectionType": "tvshows"},
    {"Id": "v-music", "Name": "Tunes", "CollectionType": "music"},
    {"Id": "v-photos", "Name": "Photos", "CollectionType": "homevideos"},
    {"Id": "v-mixed", "Name": "Mixed", "CollectionType": None},
]


def test_syncable_views_filters_types():
    result = librarypicker.syncable_views(VIEWS)
    assert [v["Id"] for v in result] == ["v-movies", "v-shows", "v-music", "v-mixed"]
    assert result[-1]["Media"] == "mixed"  # None CollectionType -> mixed


def picker_env(monkeypatch):
    FakeAddon.store.update(
        {"isLoggedIn": "true", "accessToken": "t", "serverAddress": "http://s"}
    )

    class FakeApi:
        def views(self, include_hidden=False):
            return {"Items": VIEWS}

    monkeypatch.setattr(
        "kofin.plugin.librarypicker.Api",
        type(
            "A",
            (),
            {"for_plugin": staticmethod(lambda creds: FakeApi())},
        ),
    )


def test_picker_round_trips_selection(monkeypatch):
    picker_env(monkeypatch)
    FakeAddon.store["librarySelection"] = "v-shows"
    FakeDialog.multiselect_result = [0, 2]  # Movies + Tunes

    librarypicker.select_libraries(Request("plugin://x", -1, {}))

    assert FakeAddon.store["librarySelection"] == "v-movies,v-music"
    # Pre-check reflected the stored selection.
    call = FakeDialog.calls[0]
    assert call[0] == "multiselect"
    assert call[3] == [1]  # index of v-shows among syncable candidates


def test_picker_cancel_changes_nothing(monkeypatch):
    picker_env(monkeypatch)
    FakeAddon.store["librarySelection"] = "v-shows"
    FakeDialog.multiselect_result = None

    librarypicker.select_libraries(Request("plugin://x", -1, {}))

    assert FakeAddon.store["librarySelection"] == "v-shows"


def test_picker_says_unreachable_when_the_server_is(monkeypatch):
    """A failed views() call is not "No libraries available" (30269):
    whether the server has libraries is precisely what could not be
    learned."""
    from kofin.core.http import JellyfinError

    FakeAddon.store.update(
        {"isLoggedIn": "true", "accessToken": "t", "serverAddress": "http://s"}
    )

    class Unreachable:
        def views(self, include_hidden=False):
            raise JellyfinError("offline")

    monkeypatch.setattr(
        "kofin.plugin.librarypicker.Api",
        type(
            "A",
            (),
            {"for_plugin": staticmethod(lambda creds: Unreachable())},
        ),
    )
    shown = []
    monkeypatch.setattr(
        librarypicker.toast,
        "show",
        lambda message, level=librarypicker.toast.INFO, **kwargs: shown.append(
            (message, level)
        ),
    )

    librarypicker.select_libraries(Request("plugin://x", -1, {}))

    ((message, level),) = shown
    assert message.startswith("string-30018")  # Server unreachable
    assert level == librarypicker.toast.ERROR


# --- diff engine -------------------------------------------------------------


def ready_applier(service):
    """An applier past the startup guard, baselined at construction time."""
    applier = SettingsApplier(service)
    applier.mark_ready()
    return applier


def test_additions_dispatch_sync(monkeypatch):
    seed_views(("v-movies", "Movies", "movies"))
    seed_whitelist()
    service = FakeService()
    applier = ready_applier(service)

    FakeAddon.store["librarySelection"] = "v-movies"
    applier.apply()

    assert service.library.commands == [("SyncLibrary", {"Id": "v-movies"})]


def test_removals_confirm_then_dispatch(monkeypatch):
    seed_views(("v-movies", "Movies", "movies"), ("v-shows", "Shows", "tvshows"))
    seed_whitelist("v-movies", "v-shows")
    FakeAddon.store["librarySelection"] = "v-movies,v-shows"
    service = FakeService()
    applier = ready_applier(service)

    FakeDialog.yesno_result = True
    FakeAddon.store["librarySelection"] = "v-movies"
    applier.apply()
    applier.join_removal()

    assert ("RemoveLibrary", {"Id": "v-shows"}) in service.library.commands
    assert not any(c[0] == "SyncLibrary" for c in service.library.commands)
    # The confirm listed the library by name.
    yesno = [c for c in FakeDialog.calls if c[0] == "yesno"][0]
    assert "Shows" in yesno[2]


def test_removal_declined_restores_selection(monkeypatch):
    seed_views(("v-movies", "Movies", "movies"))
    seed_whitelist("v-movies")
    FakeAddon.store["librarySelection"] = "v-movies"
    service = FakeService()
    applier = ready_applier(service)

    FakeDialog.yesno_result = False
    FakeAddon.store["librarySelection"] = ""
    applier.apply()
    applier.join_removal()

    assert service.library.commands == []
    assert FakeAddon.store["librarySelection"] == "v-movies"
    # Snapshot follows the restore: a further no-op apply dispatches nothing.
    applier.apply()
    assert service.library.commands == []


def test_a_confirmation_closed_by_a_stopped_service_restores_and_starts_nothing(
    monkeypatch,
):
    """Kodi closes the dialog when the add-on goes, and the closed dialog
    answers no: for a service that has stopped that is not a decline, so the
    selection is left as the viewer saved it and no library work starts."""
    seed_views(("v-movies", "Movies", "movies"))
    seed_whitelist("v-movies")
    FakeAddon.store["librarySelection"] = "v-movies"
    service = FakeService()
    applier = ready_applier(service)

    class ClosedByKodi:
        def yesno(self, heading, message):
            service._stopping.set()
            return False

    monkeypatch.setattr("xbmcgui.Dialog", ClosedByKodi)
    FakeAddon.store["librarySelection"] = ""
    applier.apply()
    applier.join_removal()

    assert service.dialogs == ["yesnodialog"]
    assert service.library.commands == []
    assert FakeAddon.store["librarySelection"] == ""


def test_a_confirmation_refused_by_a_stopping_service_removes_nothing(monkeypatch):
    """The service began to stop before the dialog could open: no answer, and
    nothing to remove."""
    seed_views(("v-movies", "Movies", "movies"))
    seed_whitelist("v-movies")
    service = FakeService()
    applier = ready_applier(service)

    def refuse(kind):
        service._stopping.set()
        raise DialogRefused(kind)

    monkeypatch.setattr(service, "modal", refuse)

    assert applier._confirm_removals(["v-movies"], set()) == []
    assert not any(call[0] == "yesno" for call in FakeDialog.calls)


# --- the confirmation off the callback thread ---------------------------------


class BlockingDialog:
    """A yes/no that stays up until the test releases it — a person who
    walked away mid-confirmation."""

    opened = None
    release = None
    opens = 0

    def yesno(self, heading, message):
        BlockingDialog.opens += 1
        BlockingDialog.opened.set()
        BlockingDialog.release.wait(5)
        return True


def _blocking_dialog(monkeypatch):
    import threading

    BlockingDialog.opened = threading.Event()
    BlockingDialog.release = threading.Event()
    BlockingDialog.opens = 0
    monkeypatch.setattr("xbmcgui.Dialog", BlockingDialog)


def test_the_removal_confirmation_does_not_hold_the_settings_callback(monkeypatch):
    """onSettingsChanged runs on the service main thread (Kodi delivers a
    monitor callback on the thread that created the Monitor, from inside
    its Kodi API calls); a modal inside it would hold the run loop and every
    other kofin callback until the person answered."""
    seed_views(("v-movies", "Movies", "movies"))
    seed_whitelist("v-movies")
    FakeAddon.store["librarySelection"] = "v-movies"
    service = FakeService()
    applier = ready_applier(service)
    _blocking_dialog(monkeypatch)

    FakeAddon.store["librarySelection"] = ""
    applier.apply()  # returns while the dialog is still up

    assert BlockingDialog.opened.wait(5)
    assert service.library.commands == []  # nothing decided yet

    BlockingDialog.release.set()
    applier.join_removal()
    assert service.library.commands == [("RemoveLibrary", {"Id": "v-movies"})]


def test_a_save_while_the_dialog_is_up_does_not_open_a_second(monkeypatch):
    seed_views(("v-movies", "Movies", "movies"), ("v-shows", "Shows", "tvshows"))
    seed_whitelist("v-movies", "v-shows")
    FakeAddon.store["librarySelection"] = "v-movies,v-shows"
    service = FakeService()
    applier = ready_applier(service)
    _blocking_dialog(monkeypatch)

    FakeAddon.store["librarySelection"] = "v-movies"
    applier.apply()
    assert BlockingDialog.opened.wait(5)

    FakeAddon.store["librarySelection"] = ""  # a second removal while it is up
    applier.apply()
    assert BlockingDialog.opens == 1

    BlockingDialog.release.set()
    applier.join_removal()
    assert service.library.commands == [("RemoveLibrary", {"Id": "v-shows"})]


# --- startup guard: a restart must not prompt a removal ----------------------


def test_changes_ignored_before_ready():
    """Kodi fires onSettingsChanged during its startup settings-load; the
    applier must not act until the service marks it ready."""
    seed_views(("v-movies", "Movies", "movies"))
    seed_whitelist()
    service = FakeService()
    applier = SettingsApplier(service)  # not ready

    FakeAddon.store["librarySelection"] = "v-movies"
    applier.apply()

    assert service.library.commands == []


def test_startup_transient_empty_does_not_prompt_removal():
    """A plain Kodi restart: a synced library, its id persisted in
    librarySelection, and a transient empty read at startup must NOT be taken
    as 'user removed everything'."""
    seed_views(("v-docs", "Documentaries", "tvshows"))
    seed_whitelist("v-docs")
    FakeAddon.store["librarySelection"] = "v-docs"  # persisted, correct
    service = FakeService()
    applier = SettingsApplier(service)  # snapshot reads "v-docs"

    # Startup storm: onSettingsChanged fires while a transient read returns "".
    FakeAddon.store["librarySelection"] = ""
    applier.apply()
    FakeAddon.store["librarySelection"] = "v-docs"  # settled real value
    applier.apply()

    # Nothing prompted, nothing removed.
    assert service.library.commands == []
    assert not any(c[0] == "yesno" for c in FakeDialog.calls)

    # Settings settle; the applier re-baselines to the real value.
    applier.mark_ready()
    applier.apply()
    assert service.library.commands == []
    assert not any(c[0] == "yesno" for c in FakeDialog.calls)


class FailOnceAddon(FakeAddon):
    """One Addon instantiation whose settings load failed: it hands back ""
    for the guarded setting. Every later instance reads correctly, since
    get_str builds a fresh Addon per call."""

    failed_reads = 0
    fail_setting = "librarySelection"

    def getSetting(self, setting_id: str) -> str:
        if setting_id == FailOnceAddon.fail_setting and FailOnceAddon.failed_reads:
            FailOnceAddon.failed_reads -= 1
            return ""
        return self.store.get(setting_id, "")


def test_post_ready_empty_read_is_corroborated_not_obeyed(monkeypatch):
    """A settings.xml that fails to load in a ready session reads
    librarySelection as "", which would propose every synced library for
    removal. A single failed read must never reach the handler."""
    seed_views(("v-docs", "Documentaries", "tvshows"))
    seed_whitelist("v-docs")
    FakeAddon.store["librarySelection"] = "v-docs"
    service = FakeService()
    applier = ready_applier(service)

    monkeypatch.setattr("xbmcaddon.Addon", FailOnceAddon)
    FailOnceAddon.failed_reads = 1
    applier.apply()

    # Not prompted, not removed, and the snapshot still holds the real value
    # so the library is not "already emptied" from the applier's point of view.
    assert service.library.commands == []
    assert not any(c[0] == "yesno" for c in FakeDialog.calls)
    assert applier.snapshot["librarySelection"] == "v-docs"

    # The failed read left nothing latched: a later genuine edit still applies.
    FailOnceAddon.failed_reads = 0
    seed_views(("v-docs", "Documentaries", "tvshows"), ("v-new", "New", "movies"))
    FakeAddon.store["librarySelection"] = "v-docs,v-new"
    applier.apply()
    assert service.library.commands == [("SyncLibrary", {"Id": "v-new"})]


class FailingLoadAddon(FakeAddon):
    """A settings document that will not parse: *every* setting reads back "".

    The failure comes in bursts, so re-reading hits another broken instance
    rather than a good one.
    """

    def getSetting(self, setting_id: str) -> str:
        return ""


def test_burst_read_failure_is_caught_by_the_canary(monkeypatch):
    """Re-reading is not enough when the failure persists across instances.
    An empty deviceId proves the document did not load, so the emptied
    selection is not an edit and nothing is proposed for removal."""
    seed_views(("v-docs", "Documentaries", "tvshows"))
    seed_whitelist("v-docs")
    FakeAddon.store["librarySelection"] = "v-docs"
    service = FakeService()
    applier = ready_applier(service)

    monkeypatch.setattr("xbmcaddon.Addon", FailingLoadAddon)
    applier.apply()

    assert service.library.commands == []
    assert not any(c[0] == "yesno" for c in FakeDialog.calls)
    assert applier.snapshot["librarySelection"] == "v-docs"

    # And the loop is not latched: once the document loads again, a genuine
    # edit still applies.
    monkeypatch.setattr("xbmcaddon.Addon", FakeAddon)
    seed_views(("v-docs", "Documentaries", "tvshows"), ("v-new", "New", "movies"))
    FakeAddon.store["librarySelection"] = "v-docs,v-new"
    applier.apply()
    assert service.library.commands == [("SyncLibrary", {"Id": "v-new"})]


class UnregisteredAddon:
    """Kodi's add-on-unregister window: the constructor itself raises, where
    FailingLoadAddon models a document that loaded empty."""

    def __init__(self, addon_id: str = "") -> None:
        raise RuntimeError("Unknown addon id 'plugin.video.kofin'.")


def test_an_unregistered_addon_is_caught_by_the_same_canary(monkeypatch):
    """core.settings degrades an unreadable store to empty reads rather than
    raising into the calling thread, which makes every watched setting look
    cleared at once. The canary is what keeps that from reading as a
    deselect-all: it is the same empty answer, so the whole cycle is refused."""
    seed_views(("v-docs", "Documentaries", "tvshows"))
    seed_whitelist("v-docs")
    FakeAddon.store["librarySelection"] = "v-docs"
    service = FakeService()
    applier = ready_applier(service)

    monkeypatch.setattr("xbmcaddon.Addon", UnregisteredAddon)
    applier.apply()  # must not raise, and must not act

    assert service.library.commands == []
    assert not any(c[0] == "yesno" for c in FakeDialog.calls)
    assert applier.snapshot["librarySelection"] == "v-docs"

    monkeypatch.setattr("xbmcaddon.Addon", FakeAddon)
    seed_views(("v-docs", "Documentaries", "tvshows"), ("v-new", "New", "movies"))
    FakeAddon.store["librarySelection"] = "v-docs,v-new"
    applier.apply()
    assert service.library.commands == [("SyncLibrary", {"Id": "v-new"})]


def test_deliberate_deselect_all_still_removes(monkeypatch):
    """The guard must not swallow intent: an empty selection that survives the
    corroborating re-read is a real deselect-all and proceeds to the prompt."""
    seed_views(("v-docs", "Documentaries", "tvshows"))
    seed_whitelist("v-docs")
    FakeAddon.store["librarySelection"] = "v-docs"
    service = FakeService()
    applier = ready_applier(service)

    FakeDialog.yesno_result = True
    FakeAddon.store["librarySelection"] = ""  # reads empty every time
    applier.apply()
    applier.join_removal()

    assert service.library.commands == [("RemoveLibrary", {"Id": "v-docs"})]
    assert any(c[0] == "yesno" for c in FakeDialog.calls)


def test_mark_ready_rebaselines_and_is_idempotent():
    seed_views(("v-movies", "Movies", "movies"))
    seed_whitelist()
    service = FakeService()
    applier = SettingsApplier(service)

    # A selection that arrived during startup is absorbed into the baseline,
    # not dispatched (it predates readiness).
    FakeAddon.store["librarySelection"] = "v-movies"
    applier.mark_ready()
    applier.apply()
    assert service.library.commands == []

    # A real edit after ready is dispatched. v-movies is already synced, so
    # adding v-shows dispatches only the newcomer (additions are computed
    # against the whitelist, not the snapshot).
    seed_views(("v-movies", "Movies", "movies"), ("v-shows", "Shows", "tvshows"))
    seed_whitelist("v-movies")
    FakeAddon.store["librarySelection"] = "v-movies,v-shows"
    applier.apply()
    assert service.library.commands == [("SyncLibrary", {"Id": "v-shows"})]

    # mark_ready twice does not re-baseline away a pending change.
    before = dict(applier.snapshot)
    applier.mark_ready()
    assert applier.snapshot == before


def test_mixed_whitelist_entries_survive_selection(monkeypatch):
    seed_views(("v-mixed", "Mixed", "mixed"))
    seed_whitelist("Mixed:v-mixed")
    FakeAddon.store["librarySelection"] = "v-mixed"
    service = FakeService()
    applier = ready_applier(service)

    # Selection matches the synced set -> nothing to do.
    FakeAddon.store["librarySelection"] = "v-mixed,"
    applier.apply()
    assert service.library.commands == []

    # Dropping it removes by the raw whitelist entry (Mixed: prefix kept).
    FakeDialog.yesno_result = True
    FakeAddon.store["librarySelection"] = ""
    applier.apply()
    applier.join_removal()
    assert service.library.commands == [("RemoveLibrary", {"Id": "Mixed:v-mixed"})]


def test_library_nodes_enable_disable():
    """On rewrites the tree at once and the playlists at the next pass; off
    cleans the playlists up and republishes the tree."""
    service = FakeService()
    FakeAddon.store["libraryNodes"] = "false"
    FakeAddon.store["deviceId"] = "dev-1"
    applier = ready_applier(service)
    regenerated = []
    applier._regenerate_nodes = lambda: regenerated.append(True)

    FakeAddon.store["libraryNodes"] = "true"
    applier.apply()
    assert service.library.commands == [("SyncMusicPlaylists", None)]
    assert regenerated == [True]

    service.library.commands.clear()
    FakeAddon.store["libraryNodes"] = "false"
    applier.apply()
    assert service.library.commands == [("CleanupMusicPlaylists", None)]
    assert regenerated == [True, True]


def test_unconfirmed_library_nodes_off_removes_nothing():
    """The off direction deletes files, so a false read while the settings
    document is mid-rewrite (canary empty) is ignored and the snapshot stays
    on; the real off that follows recovery still applies."""
    service = FakeService()
    FakeAddon.store["libraryNodes"] = "true"
    FakeAddon.store["deviceId"] = "dev-1"
    applier = ready_applier(service)
    regenerated = []
    applier._regenerate_nodes = lambda: regenerated.append(True)

    FakeAddon.store["libraryNodes"] = "false"
    FakeAddon.store["deviceId"] = ""
    applier.apply()
    assert service.library.commands == [] and regenerated == []
    # An empty read with the canary present is still not an explicit off.
    FakeAddon.store["deviceId"] = "dev-1"
    FakeAddon.store["libraryNodes"] = ""
    applier.apply()
    assert service.library.commands == [] and regenerated == []
    FakeAddon.store["libraryNodes"] = "false"
    applier.apply()
    assert service.library.commands == [("CleanupMusicPlaylists", None)]
    assert regenerated == [True]


@pytest.mark.parametrize("target", ["true", "false"])
def test_server_backdrop_toggle_refreshes_both_ways(target):
    """Both directions go through the service so the file on disk cannot end
    up disagreeing with the setting; force skips the daily fetch floor."""
    service = FakeService()
    FakeAddon.store["useServerBackdrop"] = "false" if target == "true" else "true"
    applier = ready_applier(service)

    FakeAddon.store["useServerBackdrop"] = target
    applier.apply()
    assert service.backdrop_refreshes == [True]


def test_downloads_enabled_toggle_builds_and_tears_down_live():
    service = FakeService()
    FakeAddon.store["downloadsEnabled"] = "false"
    applier = ready_applier(service)

    FakeAddon.store["downloadsEnabled"] = "true"
    applier.apply()
    assert service.downloads_events == ["start"]

    FakeAddon.store["downloadsEnabled"] = "false"
    applier.apply()
    assert service.downloads_events == ["start", "stop"]


def test_downloads_path_change_write_probes_the_new_root(tmp_path, monkeypatch):
    """The probe runs at apply time, not at the first download, and leaves
    nothing behind on success."""
    import os

    monkeypatch.setattr("xbmcvfs.translatePath", lambda p: str(p))
    service = FakeService()
    root = tmp_path / "newdl"
    FakeAddon.store["downloadsPath"] = ""
    applier = ready_applier(service)

    FakeAddon.store["downloadsPath"] = str(root)
    applier.apply()

    assert root.is_dir()  # probed into existence
    assert os.listdir(str(root)) == []  # and the probe file cleaned up
    assert not any(call[0] == "notification" for call in FakeDialog.calls)


# --- root-menu visibility properties (skins cannot read addon settings) ------


def _logged_in_menu_env(monkeypatch):
    """A session that would list both root entries, plus no external player."""
    from kofin.plugin import adduser

    FakeAddon.store["isLoggedIn"] = "true"
    FakeAddon.store["syncPlayEnabled"] = "true"
    FakeAddon.store["whoIsWatchingShortlist"] = adduser.SHORTLIST_ALL
    monkeypatch.setattr(
        "kofin.syncplay.offer.external_player_configured", lambda: False
    )


def test_mark_ready_publishes_root_menu_visibility(monkeypatch):
    from kofin.core import state

    _logged_in_menu_env(monkeypatch)
    ready_applier(FakeService())

    assert FakeWindow.store.get(state.PROP_MENU_WHO) == "true"
    assert FakeWindow.store.get(state.PROP_MENU_SYNCPLAY) == "true"


def test_root_menus_stay_hidden_when_logged_out(monkeypatch):
    from kofin.core import state
    from kofin.plugin import adduser

    FakeAddon.store["isLoggedIn"] = "false"
    FakeAddon.store["syncPlayEnabled"] = "true"
    FakeAddon.store["whoIsWatchingShortlist"] = adduser.SHORTLIST_ALL
    monkeypatch.setattr(
        "kofin.syncplay.offer.external_player_configured", lambda: False
    )
    ready_applier(FakeService())

    assert state.PROP_MENU_WHO not in FakeWindow.store
    assert state.PROP_MENU_SYNCPLAY not in FakeWindow.store


def test_syncplay_toggle_republishes_and_rebuilds_the_manager(monkeypatch):
    from kofin.core import state

    _logged_in_menu_env(monkeypatch)
    service = FakeService()
    applier = ready_applier(service)
    assert FakeWindow.store.get(state.PROP_MENU_SYNCPLAY) == "true"

    FakeAddon.store["syncPlayEnabled"] = "false"
    applier.apply()
    assert state.PROP_MENU_SYNCPLAY not in FakeWindow.store
    assert service.syncplay_events == ["stop"]

    FakeAddon.store["syncPlayEnabled"] = "true"
    applier.apply()
    assert FakeWindow.store.get(state.PROP_MENU_SYNCPLAY) == "true"
    assert service.syncplay_events == ["stop", "start"]


def test_empty_whos_watching_shortlist_hides_the_menu(monkeypatch):
    from kofin.core import state
    from kofin.plugin import adduser

    _logged_in_menu_env(monkeypatch)
    applier = ready_applier(FakeService())
    assert FakeWindow.store.get(state.PROP_MENU_WHO) == "true"

    FakeAddon.store["whoIsWatchingShortlist"] = adduser.SHORTLIST_NOBODY
    applier.apply()
    assert state.PROP_MENU_WHO not in FakeWindow.store
    # SyncPlay is independent of the shortlist.
    assert FakeWindow.store.get(state.PROP_MENU_SYNCPLAY) == "true"


def test_picker_lists_hidden_libraries_and_keeps_a_selected_one_it_cannot_list(
    monkeypatch,
):
    """Only an untick takes a library out of the selection: one the server
    did not list stays for the service to settle."""
    asked = []
    FakeAddon.store.update(
        {"isLoggedIn": "true", "accessToken": "t", "serverAddress": "http://s"}
    )

    class FakeApi:
        def views(self, include_hidden=False):
            asked.append(include_hidden)
            return {"Items": VIEWS}

    monkeypatch.setattr(
        "kofin.plugin.librarypicker.Api",
        type("A", (), {"for_plugin": staticmethod(lambda creds: FakeApi())}),
    )
    FakeAddon.store["librarySelection"] = "v-shows,v-deleted"
    FakeDialog.multiselect_result = [0]  # Movies alone

    librarypicker.select_libraries(Request("plugin://x", -1, {}))

    assert asked == [True]
    assert FakeAddon.store["librarySelection"] == "v-movies,v-deleted"
