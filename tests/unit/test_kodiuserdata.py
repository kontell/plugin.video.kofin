"""Kodi-side watched / resume changes pushed back to Jellyfin.

The two announcement shapes are the ones Kodi sends: the nested one from
"Mark as watched", the flat one from "Reset resume position".
"""

import json
from types import SimpleNamespace

import pytest

from kofin.core import state
from kofin.core.http import JellyfinError
from kofin.core.urls import play_path
from kofin.service import kodiuserdata
from kofin.service.kodiuserdata import (
    UPDATE_PLAYCOUNT,
    UPDATE_RESUME,
    KodiUserData,
    RowEdit,
    RowPoint,
    parse_row,
    parse_update,
)

MARK_WATCHED = {"item": {"id": 5910, "type": "episode"}, "playcount": 1}
MARK_UNWATCHED = {"item": {"id": 5910, "type": "episode"}, "playcount": 0}
RESET_RESUME = {"id": 5910, "type": "episode"}

# The same three on a row of kofin's own listings, which Kodi names by its URL.
ROW = play_path("jf-1")
NATIVE = "plugin://plugin.video.kofin/native/key/lib/movies/m1/?mode=play&id=jf-1"
ROW_WATCHED = {"file": ROW, "playcount": 1}
ROW_UNWATCHED = {"file": ROW, "playcount": 0}
ROW_RESET = {"file": ROW, "resume": {"position": 0.0, "total": 0.0}}


class RecordingApi:
    def __init__(self):
        self.calls = []

    def mark_played(self, item_id):
        self.calls.append(("played", item_id))

    def mark_unplayed(self, item_id):
        self.calls.append(("unplayed", item_id))

    def set_resume_position(self, item_id, position_ticks):
        self.calls.append(("resume", item_id, position_ticks))


@pytest.fixture(autouse=True)
def online(monkeypatch, tmp_path):
    """A connected service, with kofin.db in the test's directory."""
    from tests.unit.fakes import FakeAddon, FakeWindow

    FakeAddon.store = {}
    FakeWindow.store = {"kofin.online": "true"}
    monkeypatch.setattr("xbmcaddon.Addon", FakeAddon)
    monkeypatch.setattr("xbmcgui.Window", FakeWindow)
    monkeypatch.setattr("xbmcvfs.exists", lambda p: True)
    monkeypatch.setattr("xbmcvfs.translatePath", lambda p: str(tmp_path))
    from kofin.sync import private as sync_db

    sync_db.reset_overrides()
    sync_db.set_path_override("kofin", str(tmp_path / "kofin.db"))
    yield
    sync_db.reset_overrides()


@pytest.fixture
def kodi_resume(monkeypatch):
    """Kodi's stored resume position and play count, settable per test."""
    box = {"position": 0.0, "playcount": 0}

    def fake_rpc(query):
        request = json.loads(query)
        return json.dumps(
            {
                "result": {
                    "episodedetails": {
                        "resume": {"position": box["position"]},
                        "playcount": box["playcount"],
                    },
                    "id": request["id"],
                }
            }
        )

    monkeypatch.setattr("xbmc.executeJSONRPC", fake_rpc)
    return box


def drain(api, payloads):
    watcher = KodiUserData(api)
    for payload in payloads:
        watcher.submit(payload)
    watcher.stop()  # the sentinel queues behind the work, so this drains it
    return api.calls


# --- payload parsing ---------------------------------------------------------


def test_parse_watched_shapes():
    assert parse_update(MARK_WATCHED) == (UPDATE_PLAYCOUNT, 5910, "episode", 1)
    assert parse_update(MARK_UNWATCHED) == (UPDATE_PLAYCOUNT, 5910, "episode", 0)


def test_parse_resume_shape_is_flat():
    assert parse_update(RESET_RESUME) == (UPDATE_RESUME, 5910, "episode", 0)


def test_parse_ignores_library_adds_and_foreign_media():
    # A library add carries the nested identity with no play count.
    assert parse_update({"item": {"id": 12, "type": "movie"}, "added": True}) is None
    assert parse_update({"item": {"id": 12, "type": "tvshow"}, "playcount": 1}) is None
    assert parse_update({"id": 12, "type": "season"}) is None
    assert parse_update({"item": {"type": "movie"}, "playcount": 1}) is None
    assert parse_update({}) is None


def test_parse_covers_every_mapped_media_type():
    for media in ("movie", "episode", "musicvideo"):
        assert parse_update({"item": {"id": 7, "type": media}, "playcount": 1}) == (
            UPDATE_PLAYCOUNT,
            7,
            media,
            1,
        )


# --- pushing -----------------------------------------------------------------


def test_no_worker_thread_without_work():
    watcher = KodiUserData(RecordingApi())
    watcher.submit({"item": {"id": 1, "type": "tvshow"}, "playcount": 1})
    assert watcher._worker is None
    watcher.stop()  # a no-op, not a crash


def test_resume_query_covers_every_watched_media_type():
    from kofin.core import kodirpc

    assert set(kodirpc.RESUME_QUERY) == set(kodiuserdata.WATCHED_MEDIA)


# --- the edits go to the catalogue's outbox, never to the server directly ----


class FakeStore:
    def __init__(self):
        self.edits = []
        self.invalidated = []
        self.echoes = set()
        # The resume position the last pass filed on each item's row.
        self.filed = {}
        # The play count kofin last wrote to each item's row.
        self.written = {}

    def is_echo(self, item_id, field, value):
        return (item_id, field) in self.echoes

    def local(self, item_id, fields):
        self.edits.append((item_id, fields))

    def invalidate(self, item_ids):
        self.invalidated.extend(item_ids)

    def written_userdata(self, item_id):
        if item_id not in self.written:
            return None
        return {"playcount": self.written[item_id]}

    def mapping(self, item_id):
        from kofin.sync.backends.api.store import Mapping

        if item_id not in self.filed:
            return None
        userdata = {"playcount": 0, "resume": {"position": self.filed[item_id]}}
        return Mapping(5910, {"userdata": userdata}, "Episode")


@pytest.fixture
def outbox(monkeypatch):
    """Row 5910 is jf-ep-1 in the catalogue; everything else is not kofin's."""
    store = FakeStore()
    monkeypatch.setattr(
        "kofin.sync.backends.api.identity.mapped_item",
        lambda kodi_id, media: "jf-ep-1" if kodi_id == 5910 else None,
    )
    monkeypatch.setattr("kofin.sync.backends.api.identity.current_store", lambda: store)
    return store


def test_a_watched_mark_is_a_local_edit_for_the_pass(outbox, kodi_resume):
    outbox.written["jf-ep-1"] = 0
    kodi_resume["playcount"] = 1
    api = RecordingApi()
    assert drain(api, [MARK_WATCHED]) == []
    assert outbox.edits == [("jf-ep-1", {"playcount": 1})]


def test_the_echo_of_the_passs_own_write_is_not_an_edit(outbox, kodi_resume):
    outbox.echoes.add(("jf-ep-1", "playcount"))
    kodi_resume["playcount"] = 1
    drain(RecordingApi(), [MARK_WATCHED])
    assert outbox.edits == []


def test_a_late_echo_of_what_kofin_wrote_is_not_an_edit(outbox, kodi_resume):
    """Handled after its expectation lapsed, the announcement still matches
    what kofin last wrote to the row."""
    outbox.written["jf-ep-1"] = 0
    kodi_resume["playcount"] = 0
    drain(RecordingApi(), [MARK_UNWATCHED])
    assert outbox.edits == []


def test_a_mark_the_row_no_longer_holds_is_not_an_edit(outbox, kodi_resume):
    """A later write to the row came first: the announcement is older."""
    outbox.written["jf-ep-1"] = 2
    kodi_resume["playcount"] = 2
    drain(RecordingApi(), [MARK_UNWATCHED])
    assert outbox.edits == []


def test_an_unreadable_row_goes_to_the_pass(outbox, monkeypatch):
    monkeypatch.setattr("xbmc.executeJSONRPC", lambda query: "not json")
    drain(RecordingApi(), [MARK_WATCHED])
    assert outbox.edits == []
    assert outbox.invalidated == ["jf-ep-1"]


@pytest.mark.parametrize("filed", [1200.0, 0.0])
def test_a_reset_resume_records_kodis_own_bookmark(outbox, kodi_resume, filed):
    """Filed 0 is a first play's row until a pass files the play: the
    bookmark Kodi's player wrote at the stop is still the one reset."""
    outbox.filed["jf-ep-1"] = filed
    kodi_resume["position"] = 0.0
    drain(RecordingApi(), [RESET_RESUME])
    assert outbox.edits == [("jf-ep-1", {"position": 0.0})]


@pytest.mark.parametrize("filed", [1200.0, 0.0])
def test_the_flat_shape_without_a_reset_is_no_edit(outbox, kodi_resume, filed):
    """Kodi announces the flat shape for a change of art or title too, and a
    row that lags the server would otherwise put its older position back."""
    outbox.filed["jf-ep-1"] = filed
    kodi_resume["position"] = 600.0
    drain(RecordingApi(), [RESET_RESUME])
    assert outbox.edits == []


def test_an_unreadable_kodi_resume_writes_nothing(outbox, monkeypatch):
    monkeypatch.setattr("xbmc.executeJSONRPC", lambda query: "not json")
    drain(RecordingApi(), [RESET_RESUME])
    assert outbox.edits == []


def test_rows_kofin_did_not_sync_are_left_alone(outbox):
    foreign = {"item": {"id": 4242, "type": "movie"}, "playcount": 1}
    drain(RecordingApi(), [foreign])
    assert outbox.edits == []


# --- rows of kofin's own listings --------------------------------------------


class Screen:
    """The container on screen, as the infolabels read it: the listing's stamp
    ("" while it loads), one value a poll."""

    def __init__(self, folder=ROW, stamps=()):
        self.folder = folder
        self.stamps = list(stamps)
        self.clock = 100.0
        self.refreshes = []

    def label(self, name):
        if name == "Container.FolderPath":
            return self.folder
        assert name == "Container.Property(%s)" % state.PROP_LISTED
        return self.stamps.pop(0) if self.stamps else ""

    def sleep(self, seconds):
        self.clock += seconds


@pytest.fixture
def screen(monkeypatch):
    box = Screen()
    monkeypatch.setattr("xbmc.getInfoLabel", box.label)
    monkeypatch.setattr("xbmc.executebuiltin", box.refreshes.append)
    clock = SimpleNamespace(sleep=box.sleep, monotonic=lambda: box.clock)
    monkeypatch.setattr(kodiuserdata, "time", clock)
    return box


def apply_rows(api, payloads, playback_end=lambda item_id: None):
    """Each payload as the worker applies it, with nothing queued behind it."""
    watcher = KodiUserData(api, playback_end)
    jobs = []
    watcher._enqueue = jobs.append
    for payload in payloads:
        watcher.submit_row(payload)
    for job in jobs:
        watcher._apply_row(job)
        watcher._relist()
    return api.calls


class End:
    """A playback's end, ``after`` so long or never, of a playback that would
    make the changes in ``can``. The waits asked of it are kept."""

    def __init__(self, screen, after=None, can=(True, None)):
        self.screen = screen
        self.after = after
        self.can = can
        self.waits = []
        self.at = None

    def locate(self, at):
        self.at = at

    def can_make(self, played):
        return played in self.can

    def wait(self, seconds):
        self.waits.append(seconds)
        if self.after is not None and self.after <= seconds:
            self.screen.clock += self.after
            return True
        self.screen.clock += seconds
        return False


def test_parse_row_shapes():
    assert parse_row(ROW_WATCHED) == RowEdit("jf-1", True)
    assert parse_row(ROW_UNWATCHED) == RowEdit("jf-1", False)
    assert parse_row(ROW_RESET) == RowEdit("jf-1", None)
    stopped = {"file": ROW, "resume": {"position": 600.5, "total": 3600.0}}
    assert parse_row(stopped) == RowPoint("jf-1", 600.5)


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"file": ROW},
        {"playcount": 1},
        {"file": ROW, "resume": {}},
        {"file": ROW, "resume": None},
        {"file": ROW, "resume": {"position": "600"}},
        # A library row's file, a play with a quality of its own, and others'.
        {"file": NATIVE, "playcount": 1},
        {"file": NATIVE, "resume": {"position": 0.0, "total": 0.0}},
        {"file": ROW + "&transcode=1", "playcount": 1},
        {"file": "plugin://plugin.video.other/?mode=play&id=jf-1", "playcount": 1},
        {"file": "smb://server/film.mkv", "playcount": 1},
    ],
)
def test_parse_row_ignores_what_is_no_edit_of_a_row(payload):
    assert parse_row(payload) is None


def test_a_rows_marks_go_to_the_server(screen):
    screen.folder = ""
    assert apply_rows(RecordingApi(), [ROW_WATCHED, ROW_UNWATCHED, ROW_RESET]) == [
        ("played", "jf-1"),
        ("unplayed", "jf-1"),
        ("resume", "jf-1", 0),
    ]


def test_a_change_the_playbacks_end_follows_is_the_playbacks(screen):
    """Kodi announces what a playback made of the row as it does a mark, and
    then the stop: both its changes wait for the one end."""
    screen.folder = ""
    end = End(screen, after=0.3)
    other = {"file": play_path("jf-2"), "playcount": 1}
    calls = apply_rows(
        RecordingApi(),
        [ROW_WATCHED, ROW_RESET, other],
        playback_end=lambda item_id: end if item_id == "jf-1" else None,
    )
    assert calls == [("played", "jf-2")]
    assert screen.clock == pytest.approx(100.6)


def test_a_change_of_a_row_that_plays_on_is_a_viewers(screen):
    """Held once, from when it was heard, however many there are."""
    screen.folder = ""
    end = End(screen)
    calls = apply_rows(
        RecordingApi(), [ROW_RESET, ROW_WATCHED], playback_end=lambda item_id: end
    )
    assert calls == [("resume", "jf-1", 0), ("played", "jf-1")]
    # Asked as each was heard, and again as it came up.
    assert end.waits == [0.0, 0.0, kodiuserdata.PLAYBACK_HOLD, 0.0]


def test_a_change_the_playback_cannot_have_made_is_a_viewers_at_once(screen):
    """However soon its end: a mark half way through, and the stop after it."""
    screen.folder = ""
    end = End(screen, after=0, can=())
    calls = apply_rows(
        RecordingApi(),
        [ROW_WATCHED, ROW_UNWATCHED, ROW_RESET],
        playback_end=lambda item_id: end,
    )
    assert calls == [("played", "jf-1"), ("unplayed", "jf-1"), ("resume", "jf-1", 0)]
    assert end.waits == []


def test_whose_a_change_is_stands_from_when_it_was_heard(screen):
    """By the time it comes up the playback may have run on to its end."""
    screen.folder = ""
    end = End(screen, can=())
    watcher = KodiUserData(RecordingApi(), lambda item_id: end)
    jobs = []
    watcher._enqueue = jobs.append
    watcher.submit_row(ROW_WATCHED)
    end.can, end.after = (True, None), 0
    watcher._apply_row(jobs[0])
    assert watcher.api.calls == [("played", "jf-1")]


def test_the_resume_point_a_playback_leaves_says_where_it_stopped(screen):
    """Kodi announces it ahead of what comes after the stop. It is no edit
    itself, whoever set it."""
    end = End(screen)
    watcher = KodiUserData(
        RecordingApi(), lambda item_id: end if item_id == "jf-1" else None
    )
    for row in (ROW, play_path("jf-2")):
        watcher.submit_row({"file": row, "resume": {"position": 655.6, "total": 733.0}})
    assert end.at == 655.6
    assert watcher._worker is None


def test_a_change_a_playback_that_has_just_ended_made_is_not_even_queued(screen):
    watcher = KodiUserData(RecordingApi(), lambda item_id: End(screen, after=0))
    watcher.submit_row(ROW_WATCHED)
    assert watcher._worker is None


def test_a_change_is_held_by_the_players_own_end(screen):
    """The real one, as Player.playback_end hands it over."""
    from kofin.service.player import PlaybackEnd

    screen.folder = ""
    finishing = {"CurrentPosition": 3500.0, "Runtime": 3600 * 10_000_000}
    stopped, playing = PlaybackEnd(finishing), PlaybackEnd(finishing)
    watcher = KodiUserData(RecordingApi(), lambda item_id: playing)
    jobs = []
    watcher._enqueue = jobs.append
    watcher.submit_row(ROW_WATCHED)
    assert jobs == [RowEdit("jf-1", True, 100.0, playing)]
    stopped.has_come()
    watcher._apply_row(jobs[0]._replace(end=stopped))
    assert watcher.api.calls == []
    screen.clock += kodiuserdata.PLAYBACK_HOLD
    watcher._apply_row(jobs[0])
    assert watcher.api.calls == [("played", "jf-1")]


def test_a_mark_the_server_refuses_says_so_and_lists_nothing_again(screen, monkeypatch):
    class Refusing(RecordingApi):
        def mark_played(self, item_id):
            raise JellyfinError("away")

    toasts = []
    monkeypatch.setattr(kodiuserdata.toast, "show", lambda *args: toasts.append(args))
    screen.stamps = ["50.0"]
    apply_rows(Refusing(), [ROW_WATCHED])
    assert len(toasts) == 1
    assert screen.refreshes == []
    assert screen.stamps == ["50.0"]  # not even looked at


def test_the_worker_takes_rows_and_library_updates_alike(outbox, kodi_resume, screen):
    outbox.written["jf-ep-1"] = 0
    kodi_resume["playcount"] = 1
    api = RecordingApi()
    watcher = KodiUserData(api)
    watcher.submit_row(ROW_WATCHED)
    watcher.submit(MARK_WATCHED)
    watcher.submit_row(ROW_RESET)
    watcher.stop()
    assert api.calls == [("played", "jf-1"), ("resume", "jf-1", 0)]
    assert outbox.edits == [("jf-ep-1", {"playcount": 1})]


def test_a_listing_asked_for_before_the_mark_is_asked_for_again(screen):
    screen.stamps = ["99.9"]
    apply_rows(RecordingApi(), [ROW_WATCHED])
    assert screen.refreshes == ["Container.Refresh"]


def test_a_listing_that_has_the_mark_stands(screen):
    screen.stamps = ["100.0"]
    apply_rows(RecordingApi(), [ROW_WATCHED])
    assert screen.refreshes == []


def test_a_listing_that_is_loading_is_waited_for(screen):
    """Kodi drops a refresh it is given while the container loads."""
    screen.stamps = ["", "", "", "99.9"]
    apply_rows(RecordingApi(), [ROW_WATCHED])
    assert screen.refreshes == ["Container.Refresh"]
    assert screen.clock == pytest.approx(100.0 + 3 * kodiuserdata.RELIST_POLL)

    screen.stamps = ["", "", "999.0"]
    apply_rows(RecordingApi(), [ROW_WATCHED])
    assert screen.refreshes == ["Container.Refresh"]


def test_a_container_that_never_names_its_listing_is_left_alone(screen):
    """A search that asked the viewer for its term would ask again."""
    apply_rows(RecordingApi(), [ROW_WATCHED])
    assert screen.refreshes == []
    assert screen.clock >= 100.0 + kodiuserdata.RELIST_WAIT


@pytest.mark.parametrize("folder", ["", "videodb://movies/", "plugin://other/"])
def test_no_container_of_anyone_elses_is_listed_again(screen, folder):
    screen.folder = folder
    screen.stamps = ["1.0"]
    apply_rows(RecordingApi(), [ROW_WATCHED])
    assert screen.refreshes == []
    assert screen.clock == 100.0


def test_only_the_last_of_several_marks_lists_again(screen):
    """Marking a row with a resume point watched announces two changes."""
    screen.stamps = ["99.9"]
    api = RecordingApi()
    watcher = KodiUserData(api)
    jobs = []
    watcher._enqueue = jobs.append
    watcher.submit_row(ROW_RESET)
    watcher.submit_row(ROW_WATCHED)
    watcher._queue.put(jobs[1])
    watcher._apply_row(jobs[0])
    watcher._relist()
    assert screen.refreshes == []
    watcher._queue.get()
    watcher._apply_row(jobs[1])
    watcher._relist()
    assert screen.refreshes == ["Container.Refresh"]
    assert api.calls == [("resume", "jf-1", 0), ("played", "jf-1")]


def test_a_refresh_is_owed_once(screen):
    screen.stamps = ["99.9", "99.9"]
    watcher = KodiUserData(RecordingApi())
    watcher._apply_row(RowEdit("jf-1", True))
    watcher._relist()
    watcher._relist()
    assert screen.refreshes == ["Container.Refresh"]


@pytest.mark.parametrize(
    "second", [ROW_WATCHED, MARK_WATCHED], ids=["a refused mark", "a library update"]
)
def test_a_refresh_one_edit_is_owed_outlives_the_next_job(
    screen, monkeypatch, outbox, kodi_resume, second
):
    """The reset went through; the job behind it lists nothing itself."""

    class RefusingMarks(RecordingApi):
        def mark_played(self, item_id):
            raise JellyfinError("away")

    monkeypatch.setattr(kodiuserdata.toast, "show", lambda *args: None)
    screen.stamps = ["99.9"]
    api = RefusingMarks()
    watcher = KodiUserData(api)
    watcher._enqueue = watcher._queue.put
    watcher.submit_row(ROW_RESET)
    (watcher.submit if second is MARK_WATCHED else watcher.submit_row)(second)

    class Drained(Exception):
        pass

    # The worker's own loop, up to the job it would wait for.
    def get(block=True):
        if watcher._queue.empty():
            raise Drained
        return take()

    take = watcher._queue.get
    monkeypatch.setattr(watcher._queue, "get", get)
    with pytest.raises(Drained):
        watcher._run()
    assert api.calls == [("resume", "jf-1", 0)]
    assert screen.refreshes == ["Container.Refresh"]
