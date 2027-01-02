"""Builders, fixtures and stand-ins shared by the API backend tests."""

import copy
import queue
import threading
from types import SimpleNamespace

import pytest

from kofin.sync.backends.api import capabilities

from kofin.core import kodirpc
from kofin.core.http import HttpError
from kofin.sync import private
from kofin.sync.backends.api import announce, native
from kofin.sync.backends.api.library import Library
from kofin.sync.backends.api.native import Native
from kofin.sync.backends.api.store import Store, namespace
from tests.unit.apikodi import SERVER, Kodi

LIB = "1" * 32
LIB2 = "2" * 32
SHOW = "a1" * 16
SHOW2 = "b2" * 16
ALBUM = "c3" * 16
ALBUM2 = "d4" * 16
ARTIST = "e5" * 16
ARTIST2 = "f6" * 16


def movie(item_id="a", **values):
    item = dict(
        Id=item_id,
        Type="Movie",
        Name="Fixture " + item_id,
        Overview="Original",
        RunTimeTicks=1200000000,
        UserData={"Played": False, "PlaybackPositionTicks": 120000000},
        MediaStreams=[
            {"Type": "Video", "Codec": "h264", "Width": 1920, "Height": 1080}
        ],
        People=[{"Name": "Fixture actor", "Type": "Actor", "Role": "Original"}],
    )
    item.update(values)
    return item


def series(item_id=SHOW, **values):
    item = dict(
        Id=item_id,
        Type="Series",
        Name="Show " + item_id[:2],
        Overview="About the show",
        PremiereDate="2001-02-03T00:00:00Z",
        Status="Ended",
        Genres=["Drama"],
        People=[{"Name": "Lead", "Type": "Actor", "Role": "Self"}],
        ProviderIds={"Tvdb": "77"},
        UserData={"IsFavorite": True},
    )
    item.update(values)
    return item


def season(item_id, series_id=SHOW, number=1, **values):
    item = dict(
        Id=item_id,
        Type="Season",
        Name="Season %d" % number,
        IndexNumber=number,
        SeriesId=series_id,
        Overview="",
    )
    item.update(values)
    return item


def episode(item_id, series_id=SHOW, season_number=1, number=1, **values):
    item = dict(
        Id=item_id,
        Type="Episode",
        Name="Episode " + item_id,
        SeriesId=series_id,
        SeriesName="Show",
        ParentIndexNumber=season_number,
        IndexNumber=number,
        Overview="Plot",
        RunTimeTicks=600000000,
        PremiereDate="2001-02-10T00:00:00Z",
        UserData={"Played": False, "PlaybackPositionTicks": 0},
        MediaStreams=[{"Type": "Video", "Codec": "h264"}],
        People=[{"Name": "Guest", "Type": "GuestStar"}],
    )
    item.update(values)
    return item


def musicvideo(item_id="m", **values):
    item = dict(
        Id=item_id,
        Type="MusicVideo",
        Name="Clip " + item_id,
        Artists=["Band"],
        Album="Album",
        RunTimeTicks=2000000000,
        UserData={"Played": False, "PlaybackPositionTicks": 0},
        MediaStreams=[{"Type": "Video", "Codec": "h264"}],
        People=[],
    )
    item.update(values)
    return item


def artist(item_id=ARTIST, name="Band", **values):
    item = dict(
        Id=item_id,
        Type="MusicArtist",
        Name=name,
        Overview="About the band",
        ImageTags={"Primary": "ap"},
        BackdropImageTags=["ab"],
        ProviderIds={"MusicBrainzArtist": "mb-artist-" + item_id[:2]},
    )
    item.update(values)
    return item


def album(item_id=ALBUM, artist_id=ARTIST, name="Record", **values):
    item = dict(
        Id=item_id,
        Type="MusicAlbum",
        Name=name,
        AlbumArtists=[{"Name": "Band", "Id": artist_id}],
        ArtistItems=[{"Name": "Band", "Id": artist_id}],
        ProductionYear=1999,
        PremiereDate="1999-05-01T00:00:00Z",
        Overview="Liner notes",
        ImageTags={"Primary": "cover"},
        BackdropImageTags=[],
        ProviderIds={"MusicBrainzAlbum": "mb-album-" + item_id[:2]},
        DateCreated="2023-11-15T19:17:57.88Z",
    )
    item.update(values)
    return item


def song(item_id, album_id=ALBUM, number=1, artist_id=ARTIST, **values):
    item = dict(
        Id=item_id,
        Type="Audio",
        Name="Track %d" % number,
        Album="Record",
        AlbumId=album_id,
        AlbumArtists=[{"Name": "Band", "Id": artist_id}],
        ArtistItems=[{"Name": "Band", "Id": artist_id}],
        Artists=["Band"],
        Genres=["Rock"],
        IndexNumber=number,
        ParentIndexNumber=1,
        RunTimeTicks=2000000000,
        ProductionYear=1999,
        PremiereDate="1999-05-01T00:00:00Z",
        ProviderIds={"MusicBrainzTrack": "mb-track-" + item_id},
        MediaSources=[{"Size": 1000 + number, "Container": "flac"}],
        UserData={"Played": False, "PlayCount": 0, "PlaybackPositionTicks": 0},
        DateCreated="2023-11-15T19:18:34.08Z",
    )
    if album_id is None:
        item.pop("AlbumId")
        item.pop("Album")
    item.update(values)
    return item


def album_bundle(album_id=ALBUM, artist_id=ARTIST, songs=3, prefix="t", **values):
    """An artist, an album and its songs, as an enumeration lists them. A
    second artist gets its own name: Kodi keeps one artist row per name."""
    name = "Band" if artist_id == ARTIST else "Act " + artist_id[:2]
    credit = [{"Name": name, "Id": artist_id}]
    items = [
        artist(artist_id, name),
        album(album_id, artist_id, AlbumArtists=credit, ArtistItems=credit, **values),
    ]
    for number in range(1, songs + 1):
        items.append(
            song(
                "%s%s%d" % (prefix, album_id[:2], number),
                album_id,
                number,
                artist_id,
                AlbumArtists=credit,
                ArtistItems=credit,
                Artists=[name],
            )
        )
    return items


def boxset(item_id, name, members, **values):
    item = dict(Id=item_id, Type="BoxSet", Name=name, KofinMembers=sorted(members))
    item.update(values)
    return item


def show_bundle(series_id=SHOW, episodes=2, seasons=(1,), prefix="e"):
    items = [series(series_id)]
    for number in seasons:
        items.append(season(series_id[:4] + "s%d" % number, series_id, number))
    for index in range(episodes):
        items.append(
            episode(
                "%s%s%d" % (prefix, series_id[:2], index + 1),
                series_id,
                seasons[0],
                index + 1,
            )
        )
    return items


@pytest.fixture
def store(tmp_path, monkeypatch):
    private.reset_overrides()
    private.set_path_override("kofin", str(tmp_path / "kofin.db"))
    monkeypatch.setattr(private, "addon_data_path", lambda: str(tmp_path))
    store = Store(namespace("server", "user"))
    store.initialize(SERVER)
    yield store
    private.reset_overrides()


@pytest.fixture
def kodi(store, monkeypatch):
    """The fake answers at kodirpc, so every module's ``rpc`` reaches it."""
    from tests.unit.fakes import FakeAddon

    # A settings store that keeps what the pass writes (the movie-binding
    # marker), fresh per test.
    FakeAddon.store = {}
    monkeypatch.setattr("xbmcaddon.Addon", FakeAddon)
    # Every feature on (a Kodi 23 carrying the kontell/xbmc changes); a test
    # of a Piers narrows it (the ``piers`` fixture).
    monkeypatch.setattr(capabilities, "features", lambda: capabilities.ALL)
    fake = Kodi(store)

    def call(method, params=None):
        try:
            return fake.rpc(method, params)
        except RuntimeError:
            return None

    def batch(requests):
        return [call(method, params) for method, params in requests]

    monkeypatch.setattr(kodirpc, "call", call)
    monkeypatch.setattr(kodirpc, "batch", batch)
    # The music scanner is "busy" exactly while the pass holds it.
    monkeypatch.setattr(
        native.xbmc,
        "getCondVisibility",
        lambda flag: flag == "Library.IsScanningMusic" and fake.holding,
    )
    fake.hold_tokens = []

    def set_hold(scanner):
        fake.hold_tokens.append(scanner)
        return "token"

    def clear_hold(scanner):
        if fake.holding:
            fake.holding = False
            fake.monitor.music_finished += 1

    monkeypatch.setattr(native.state, "set_native_hold", set_hold)
    monkeypatch.setattr(native.state, "clear_native_hold", clear_hold)
    monkeypatch.setattr(
        native,
        "Monitor",
        lambda: SimpleNamespace(
            finished=0,
            music_finished=0,
            cleaned=0,
            music_cleaned=0,
            removed=0,
            lost=set(),
            waitForAbort=lambda _: False,
        ),
    )
    fake.builtins = []
    monkeypatch.setattr(native.xbmc, "executebuiltin", fake.builtins.append)
    return fake


@pytest.fixture
def piers(kodi, monkeypatch):
    """The same fake Kodi as a Piers: the baseline, every feature off."""
    monkeypatch.setattr(capabilities, "features", lambda: frozenset())
    return kodi


@pytest.fixture
def backend(store, kodi):
    backend = Native(store)
    kodi.monitor = backend.monitor
    return backend


def methods(kodi, name):
    return [p for m, p in kodi.calls if m == name]


class Server:
    """A Jellyfin stand-in: libraries of items, collections, change feed."""

    server = SERVER
    user_id = "user"

    def __init__(self, libraries, boxsets=(), views=None):
        self.libraries = libraries
        self.boxsets = list(boxsets)
        self.views_list = views or [
            {"Id": lib, "CollectionType": collection, "Name": "Lib " + lib[:1]}
            for lib, collection in (
                (LIB, "movies"),
                (LIB2, "tvshows"),
            )
        ]
        self.music = None
        self.updated = []
        self.deleted = set()
        # Libraries the user hid from My Media, and ids answering 404.
        self.hidden = set()
        self.gone = set()

    def views(self, include_hidden=False):
        return {
            "Items": [
                view
                for view in self.views_list
                if include_hidden or view["Id"] not in self.hidden
            ]
        }

    def all_items(self):
        for items in self.libraries.values():
            yield from items
        yield from self.boxsets

    def item(self, item_id):
        if item_id in self.gone:
            raise HttpError(404, "GET /Items/%s -> 404" % item_id)
        for item in self.all_items():
            if item["Id"] == item_id:
                return copy.deepcopy(item)
        raise OSError("item no longer available")

    def items(self, params, paced=False):
        if params.get("Ids"):
            wanted = params["Ids"].split(",")
            within = (
                self.libraries[params["ParentId"]]
                if params.get("ParentId") in self.libraries
                else self.all_items()
            )
            rows = [copy.deepcopy(i) for i in within if i["Id"] in wanted]
            # Jellyfin answers an artist by id whatever the ParentId.
            found = {i["Id"] for i in rows}
            artists = {
                i["Id"]: i
                for i in self.all_items()
                if i["Type"] == "MusicArtist" and i["Id"] in wanted
            }
            rows += [copy.deepcopy(a) for key, a in artists.items() if key not in found]
            return {"Items": rows, "TotalRecordCount": len(rows)}
        types = (params.get("IncludeItemTypes") or "").split(",")
        parent = params.get("ParentId")
        if params.get("ArtistIds"):
            rows = [
                copy.deepcopy(i)
                for i in self.libraries.get(parent, [])
                if i["Type"] in types
                and params["ArtistIds"]
                in {
                    credit.get("Id")
                    for credit in (i.get("AlbumArtists") or [])
                    + (i.get("ArtistItems") or [])
                }
            ]
            return {"Items": rows[: params.get("Limit", len(rows))]}
        if parent in self.libraries:
            rows = [i for i in self.libraries[parent] if i["Type"] in types]
        elif parent:
            box = next(b for b in self.boxsets if b["Id"] == parent)
            rows = [{"Id": m, "Type": "Movie"} for m in box["KofinMembers"]]
        else:
            rows = [b for b in self.boxsets if "BoxSet" in types]
        if params.get("MinDateLastSaved"):
            rows = [
                r
                for r in rows
                if r.get("DateLastSaved", "") >= params["MinDateLastSaved"]
            ]
        start = params.get("StartIndex", 0)
        limit = params.get("Limit", len(rows))
        return {
            "Items": copy.deepcopy(rows[start : start + limit]),
            "TotalRecordCount": len(rows),
        }

    def ancestors(self, item_id):
        # An artist Jellyfin made from tags is under no library folder.
        for lib, items in self.libraries.items():
            if any(i["Id"] == item_id and i["Type"] != "MusicArtist" for i in items):
                return [{"Id": lib, "Type": "CollectionFolder"}]
        return []

    def update_user_data(self, item_id, payload):
        self.updated.append((item_id, payload))


def worker(store, server, selected, monkeypatch, feed=None):
    from kofin.sync.backends.api import library

    w = Library.__new__(Library)
    w.store = store
    w.api = server
    w.player = None
    w._stop_event = SimpleNamespace(is_set=lambda: False, wait=lambda s: False)
    w._reload_owed = set()
    w._catchup_due = 0.0
    w._full_due = False
    w._repair = False
    w._bindings_due = 0.0
    w._settings_due = 0.0
    w._failure = None
    w._failure_delay = 0.0
    w._retry_at = 0.0
    w._failed_with = None
    w._repeated = None
    w._next_try = 0.0
    w._work_failures = {}
    w._work_delay = library.RETRY_FIRST
    w._work_failed_with = ()
    w.changefeed = feed
    w._unsynced_tried = set()
    w._listed = None
    w._missing = {}
    w._rebuilding = set()
    w._first_attended = False
    # Listing a library again for new fields has its own tests.
    w.stale_listings = lambda: []
    w._held_userdata = {}
    w._playlists_due = False
    w._playlists_check = False
    w._playlists_named = set()
    w._subscription_etags = {}
    w._pass_settling = False
    w._listings = {}
    w.arrivals = announce.Arrivals()
    w._queue = queue.Queue()
    w._woken = threading.Event()
    w._published_at = 0.0
    w._pending_since = None
    # A pass right after a publish, as the tests expect; the settling has
    # its own test.
    monkeypatch.setattr(library, "PASS_SETTLE", 0.0)
    selections = (
        selected
        if isinstance(selected, list) and selected and isinstance(selected[0], list)
        else [list(selected)]
    )
    replies = iter(selections)
    last = [selections[-1]]

    def get_list(_):
        try:
            last[0] = next(replies)
        except StopIteration:
            pass
        return last[0]

    monkeypatch.setattr(library.settings, "get_list", get_list)
    # A logged-in profile's store answers: deviceId is never empty after a
    # login, and an empty selection is believed only beside it.
    monkeypatch.setattr(
        library.settings, "get_str", lambda key: "device" if key == "deviceId" else ""
    )
    monkeypatch.setattr(library.settings, "set_str", lambda *_: None)
    monkeypatch.setattr(library.private, "get_sync", lambda: {"Whitelist": []})
    monkeypatch.setattr(library.private, "save_sync", lambda state: None)
    # The coordinator republishes the node tree when the selection moves, and
    # under the stubs its paths are relative: it would write kofin/ and Kofin/
    # into the working directory.
    monkeypatch.setattr("kofin.sync.dynamic.publish", lambda *a, **k: None)
    if feed is None:
        monkeypatch.setattr(library.changefeed, "detect", lambda api: None)
    return w


class Feed:
    tier = "kofin"

    def __init__(self, records, userdata=(), server_time=1000, retention=None):
        self.records = records
        self.userdata = list(userdata)
        self.server_time = server_time
        self.retention = retention
        self.asked = []

    def changes(self, last_sync, include, libraries=None):
        from kofin.sync.changefeed import ChangeSet, Envelope

        self.asked.append((last_sync, tuple(include), tuple(libraries or ())))
        return ChangeSet(
            records=list(self.records),
            userdata=self.userdata,
            envelope=Envelope(
                server_time=self.server_time, retention_cutoff=self.retention
            ),
        )

    def server_now(self):
        return self.server_time
