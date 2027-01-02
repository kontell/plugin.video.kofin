"""Enumeration, catch-up, events and the loop, with a Jellyfin stand-in."""

import time
from types import SimpleNamespace

import pytest

from kofin.sync.backends.api.library import fetch_kind
from tests.unit.apifixtures import (  # noqa: F401
    LIB,
    LIB2,
    SHOW,
    Feed,
    Server,
    boxset,
    episode,
    movie,
    season,
    series,
    show_bundle,
    store,
    worker,
)


@pytest.mark.parametrize(
    "pages",
    [
        [
            {"Items": [movie()], "TotalRecordCount": 2},
            {"Items": [], "TotalRecordCount": 2},
        ],
        [
            {"Items": [movie()], "TotalRecordCount": 2},
            {"Items": [movie()], "TotalRecordCount": 2},
        ],
        [
            {"Items": [movie()], "TotalRecordCount": 2},
            {"Items": [movie("b")], "TotalRecordCount": 3},
        ],
        [{"Items": []}],
        [{"Items": [movie()], "TotalRecordCount": 0}],
        [{"Items": [episode("e", SeriesId=None)], "TotalRecordCount": 1}],
    ],
)
def test_partial_enumeration_never_changes_store(store, pages):
    store.publish([movie()], library=LIB)
    before = store.records(), store.generation()
    replies = iter(pages)
    api = SimpleNamespace(user_id="u", items=lambda params, paced=False: next(replies))
    kind = pages[0]["Items"][0]["Type"] if pages[0]["Items"] else "Movie"
    with pytest.raises(ValueError):
        store.publish(fetch_kind(api, LIB, kind), library=LIB)
    assert (store.records(), store.generation()) == before


def test_pagination_uses_supported_sort_keys_and_compacts():
    seen = []

    def page(params, paced=False):
        seen.append(params)
        return {
            "Items": [movie(ImageBlurHashes={"Primary": {}})],
            "TotalRecordCount": 1,
        }

    rows = fetch_kind(SimpleNamespace(user_id="u", items=page), LIB, "Movie")
    assert "ImageBlurHashes" not in rows[0]
    assert seen[0]["SortBy"] == "DateCreated,SortName"
    assert seen[0]["IncludeItemTypes"] == "Movie"


def test_full_enumeration_publishes_every_kind_after_all_fetches(store, monkeypatch):
    server = Server(
        {LIB: [movie(), movie("b")], LIB2: show_bundle()},
        boxsets=[boxset("box", "Pair", ["a", "b"])],
    )
    w = worker(store, server, [LIB, LIB2], monkeypatch)
    failing = server.items

    def flaky(params, paced=False):
        if (
            params.get("ParentId") == LIB2
            and params.get("IncludeItemTypes") == "Episode"
        ):
            raise OSError("offline")
        return failing(params)

    server.items = flaky
    with pytest.raises(OSError):
        w.full_sync()
    assert store.records(pinned=False) == {}
    server.items = failing
    w.full_sync()
    records = store.records(pinned=False)
    assert {r.kind for r in records.values()} == {
        "Movie",
        "Series",
        "Season",
        "Episode",
        "BoxSet",
    }
    assert records["ea11"].library == LIB2 and records["ea11"].parent_id == SHOW
    assert records["box"].library == ""
    assert store.watermark()[0] and store.watermark()[1]
    assert w._repair
    # A later complete pass that lost a show tombstones it and its children.
    server.libraries[LIB2] = show_bundle(episodes=1)
    w.full_sync()
    assert store.state("ea12").operation == "remove"
    assert store.state("ea11").operation == "upsert"


def test_enumeration_drops_a_library_deselected_meanwhile(store, monkeypatch):
    server = Server({LIB: [movie()], LIB2: show_bundle()})
    w = worker(store, server, [[LIB, LIB2], [LIB2]], monkeypatch)
    w.full_sync()
    assert set(store.records(pinned=False)) == {SHOW, SHOW[:4] + "s1", "ea11", "ea12"}


def test_enumeration_publishes_nothing_when_the_selection_emptied(store, monkeypatch):
    store.publish([movie()], library=LIB)
    before = store.records(pinned=False), store.pending()
    server = Server({LIB: [movie("b")]})
    w = worker(store, server, [[LIB], []], monkeypatch)
    w.full_sync()
    assert (store.records(pinned=False), store.pending()) == before


def test_sync_library_enumerates_only_the_named_library(store, monkeypatch):
    server = Server({LIB: [movie()], LIB2: show_bundle()})
    w = worker(store, server, [LIB, LIB2], monkeypatch)
    store.set_watermark(watermark="2026-10-08T00:00:00Z", enumerated=time.time())
    w.command("SyncLibrary", {"Id": LIB})
    assert set(store.records(pinned=False)) == {"a"}
    assert not w._repair and not w._full_due


def test_a_first_selection_is_listed_once(store, monkeypatch):
    """Nothing has been listed whole on a new profile, so the command leaves
    its library to the refresh that follows in the same tick, which lists
    every selected library."""
    server = Server({LIB: [movie()], LIB2: show_bundle()})
    w = worker(store, server, [LIB, LIB2], monkeypatch)
    listings = []
    items = server.items
    server.items = lambda params, paced=False: listings.append(
        params.get("ParentId")
    ) or items(params)
    w.command("SyncLibrary", {"Id": LIB})
    assert listings == [] and w._full_due
    w.refresh()
    assert set(store.records(pinned=False)) >= {"a", SHOW}
    # Each library was asked for once per kind, and the profile is listed.
    assert listings.count(LIB) == 1
    assert store.watermark()[1]


def _named_states(monkeypatch):
    """Give the states their string ids for names."""
    from kofin.sync.backends.api import library

    monkeypatch.setattr(library.settings, "localized", lambda i: "L%d" % i)
    monkeypatch.setattr(library.xbmc, "getLocalizedString", lambda i: "K%d" % i)


def test_a_first_listing_is_named_in_the_status_while_it_runs(store, monkeypatch):
    from kofin.sync.backends.api import status

    server = Server({LIB: [movie()], LIB2: show_bundle()})
    w = worker(store, server, [LIB, LIB2], monkeypatch)
    _named_states(monkeypatch)
    seen = []
    items = server.items
    server.items = lambda params, paced=False: seen.append(status.read()) or items(
        params
    )

    w.full_sync()

    assert seen[0]["state"] == "L30401"
    assert sorted(seen[0]["listing"]) == sorted(
        view["Name"] for view in server.views()["Items"]
    )
    # Published and waiting for the pass: still updating, nothing being listed.
    assert status.read()["state"] == "L30401" and status.read()["listing"] == []
    assert status.read()["since"] == seen[0]["since"]


def test_a_listing_that_leaves_nothing_to_apply_ends_the_update(store, monkeypatch):
    from kofin.sync.backends.api import status

    w = worker(store, Server({}), [], monkeypatch)
    _named_states(monkeypatch)

    w.full_sync([LIB])

    assert status.read()["state"] == "K20177"


def test_catch_up_applies_feed_records_and_advances_the_watermark(store, monkeypatch):
    from kofin.sync.backends.api.library import CATCHUP_OVERLAP
    from kofin.sync.changefeed import ChangeRecord, unix_to_watermark

    server = Server({LIB: [movie(), movie("b")], LIB2: show_bundle()})
    store.publish([movie(), movie("b")], library=LIB)
    store.set_watermark(watermark=unix_to_watermark(500), enumerated=time.time())
    server.libraries[LIB][0]["Overview"] = "Edited"
    feed = Feed(
        [
            ChangeRecord("a", "Updated", library_ids=[LIB]),
            ChangeRecord("b", "Removed"),
            ChangeRecord("ea11", "Added", library_ids=[LIB2]),
            ChangeRecord(SHOW, "Added", library_ids=[LIB2]),
            ChangeRecord("zz", "Added", library_ids=["9" * 32]),
        ],
        userdata=[{"ItemId": "a", "Played": True, "PlayCount": 2}],
        server_time=1200,
    )
    w = worker(store, server, [LIB, LIB2], monkeypatch, feed=feed)
    w.catch_up()
    records = store.records(pinned=False)
    assert records["a"].item["Overview"] == "Edited"
    assert records["a"].item["UserData"]["PlayCount"] == 2
    assert store.state("b").operation == "remove"
    assert records["ea11"].library == LIB2 and records[SHOW].library == LIB2
    assert "zz" not in records
    assert store.watermark()[0] == unix_to_watermark(1200 - CATCHUP_OVERLAP)
    assert feed.asked[0][1] == (
        "movies",
        "tvshows",
        "boxsets",
        "musicvideos",
        "music",
    )
    assert set(feed.asked[0][2]) == {LIB, LIB2}


def test_catch_up_retention_overrun_schedules_a_full_pass(store, monkeypatch):
    from kofin.sync.changefeed import unix_to_watermark

    server = Server({LIB: [movie()]})
    store.set_watermark(watermark=unix_to_watermark(500), enumerated=time.time())
    w = worker(
        store,
        server,
        [LIB],
        monkeypatch,
        feed=Feed([], server_time=9000, retention=8000),
    )
    w.catch_up()
    assert w._full_due


def test_catch_up_without_a_companion_uses_the_save_date(store, monkeypatch):
    from kofin.sync.changefeed import unix_to_watermark

    server = Server(
        {
            LIB: [
                movie(DateLastSaved="2026-10-09T00:00:00Z"),
                movie("b", DateLastSaved="2026-01-01T00:00:00Z"),
            ]
        }
    )
    store.set_watermark(watermark="2026-10-08T00:00:00Z", enumerated=time.time())
    w = worker(store, server, [LIB], monkeypatch)
    w.catch_up()
    assert set(store.records(pinned=False)) == {"a"}
    assert store.watermark()[0] > "2026-10-08T00:00:00Z"
    assert unix_to_watermark(0) < store.watermark()[0]


def test_a_record_written_after_a_catch_up_read_past_its_stamp_is_still_read(
    store, monkeypatch
):
    """The sync queue can write a record after a catch-up has read past the
    time the record is stamped with: the next catch-up still asks from
    before it."""
    from kofin.sync.changefeed import (
        ChangeRecord,
        unix_to_watermark,
        watermark_to_unix,
    )

    class Queue(Feed):
        """Serves the records written by then, stamped after the cursor."""

        def __init__(self):
            super().__init__([])
            self.written = []

        def changes(self, last_sync, include, libraries=None):
            since = watermark_to_unix(last_sync)
            self.records = [r for stamp, r in self.written if stamp > since]
            return super().changes(last_sync, include, libraries)

    server = Server({LIB: [movie(), movie("b")]})
    store.publish([movie()], library=LIB)
    store.set_watermark(watermark=unix_to_watermark(500), enumerated=time.time())
    feed = Queue()
    w = worker(store, server, [LIB], monkeypatch, feed=feed)
    feed.server_time = 1000
    w.catch_up()
    # Changed at 998, and written once that catch-up had read the queue.
    feed.written.append((998, ChangeRecord("b", "Added", library_ids=[LIB])))
    feed.server_time = 1100
    w.catch_up()
    assert "b" in store.records(pinned=False)


def test_a_catch_up_whose_probe_could_not_say_reads_no_save_dates(store, monkeypatch):
    """Only a 404 says the server has no companion. Read as none, a probe
    that timed out had the catch-up take the save dates, which see no
    deletion, and move the cursor past the feed's removals."""
    from kofin.core.http import HttpError, ServerUnreachable
    from kofin.sync.backends.api import library
    from kofin.sync.changefeed import detect

    server = Server({LIB: [movie(DateLastSaved="2026-10-09T00:00:00Z")]})
    store.set_watermark(watermark="2026-10-08T00:00:00Z", enumerated=time.time())
    w = worker(store, server, [LIB], monkeypatch)
    monkeypatch.setattr(library.changefeed, "detect", detect)

    def timed_out():
        raise ServerUnreachable("GET /Kofin/SyncQueue/Info: timed out")

    def absent():
        raise HttpError(404, "GET /Jellyfin.Plugin.KodiSyncQueue/GetServerDateTime")

    server.kofin_sync_info = timed_out
    server.server_time = absent
    with pytest.raises(ServerUnreachable):
        w.catch_up()
    assert store.watermark()[0] == "2026-10-08T00:00:00Z"
    assert store.records(pinned=False) == {}
    # A complete listing needs only a clock, and takes Kodi's.
    w.full_sync()
    assert set(store.records(pinned=False)) == {"a"}


@pytest.mark.parametrize(
    "days, age, full",
    [(0, 30, False), (1, 0.5, False), (1, 1.5, True), (7, 2, False), (7, 8, True)],
)
def test_the_scheduled_full_update_follows_the_setting(
    store, monkeypatch, days, age, full
):
    """Off by default: a stale stamp is a catch-up, not a complete listing,
    unless the viewer chose a schedule and it has run out."""
    from kofin.sync.backends.api import library

    store.set_watermark(watermark="2026-10-08T00:00:00Z", enumerated=1000.0)
    w = worker(store, Server({LIB: [movie()]}), [LIB], monkeypatch)
    monkeypatch.setattr(library.private, "get_sync", lambda: {"Whitelist": [LIB]})
    monkeypatch.setattr(
        library.settings,
        "get_int",
        lambda key: days if key == "fullUpdateInterval" else 0,
    )
    monkeypatch.setattr(library.time, "time", lambda: 1000.0 + age * library.DAY)
    ran = []
    monkeypatch.setattr(w, "full_sync", lambda libraries=None: ran.append("full"))
    monkeypatch.setattr(w, "catch_up", lambda: ran.append("catch-up"))
    w.refresh()
    assert ran == (["full"] if full else ["catch-up"])


def test_a_complete_listing_that_fails_is_tried_again_half_a_minute_on(
    store, monkeypatch
):
    """Not on every failed tick; and a viewer's request is not held by the
    wait."""
    from kofin.sync.backends.api import library

    server = Server({LIB: [movie()]})
    w = worker(store, server, [LIB], monkeypatch)
    clock = [100.0]
    monkeypatch.setattr(library.time, "monotonic", lambda: clock[0])
    asked = []

    def away(include_hidden=False):
        asked.append(clock[0])
        raise OSError("server away")

    server.views = away

    def tick():
        try:
            w.refresh()
        except OSError:
            pass

    for _ in range(11):
        tick()
        # A failed tick waits five seconds, then half a second.
        clock[0] += 5.5
    assert asked == [100.0, 133.0]
    w.command("UpdateLibrary", {})
    tick()
    assert asked == [100.0, 133.0, 160.5]


@pytest.mark.parametrize("selection", [[], ["0" * 32]])
def test_a_complete_listing_with_nothing_to_publish_is_stamped(
    store, monkeypatch, selection
):
    """Nothing selected (the only library unticked before its first import
    finished), or a selection naming another server's libraries: the
    listing is complete all the same, and not asked for again."""
    server = Server({LIB: [movie()]})
    server.gone = {"0" * 32}
    w = worker(store, server, selection, monkeypatch)
    w.refresh()
    assert store.watermark()[1]
    ran = []
    monkeypatch.setattr(w, "full_sync", lambda libraries=None: ran.append(libraries))
    for _ in range(5):
        w.refresh()
    assert None not in ran


@pytest.mark.parametrize(
    "selections",
    [
        [[]],
        # Read whole for the listing, blank at the read after it.
        [[LIB], [LIB], []],
    ],
)
def test_a_selection_the_settings_store_did_not_answer_for_is_no_listing(
    store, monkeypatch, selections
):
    """A store Kodi has unregistered, or a settings document that did not
    load, reads every string blank, deviceId included: the listing fails as
    a server error does, with nothing published, the cursor where it was,
    and the complete listing still due."""
    from kofin.sync.backends.api import library
    from kofin.sync.changefeed import unix_to_watermark

    store.set_watermark(watermark=unix_to_watermark(500), enumerated=1000.0)
    w = worker(store, Server({LIB: [movie()]}), selections, monkeypatch)
    monkeypatch.setattr(library.settings, "get_str", lambda key: "")
    w.command("UpdateLibrary", {})

    with pytest.raises(RuntimeError):
        w.refresh()

    assert store.watermark() == (unix_to_watermark(500), 1000.0)
    assert store.records(pinned=False) == {}
    assert w._full_due


def test_a_retention_overrun_is_listed_whole_on_the_next_tick(store, monkeypatch):
    from kofin.sync.backends.api import library
    from kofin.sync.changefeed import unix_to_watermark

    store.set_watermark(watermark=unix_to_watermark(500), enumerated=time.time())
    feed = Feed([], server_time=9000, retention=8000)
    w = worker(store, Server({LIB: [movie()]}), [LIB], monkeypatch, feed=feed)
    monkeypatch.setattr(library.private, "get_sync", lambda: {"Whitelist": [LIB]})
    ran = []
    monkeypatch.setattr(w, "full_sync", lambda libraries=None: ran.append(libraries))
    w.refresh()
    assert len(feed.asked) == 1 and ran == []
    w.refresh()
    assert ran == [None]


def test_the_listing_asks_for_a_movie_s_original_title(store, monkeypatch):
    """Jellyfin leaves OriginalTitle out of a listing unless it is asked
    for."""
    from kofin.sync.backends.api import library, metadata

    assert "OriginalTitle" in library.FIELDS.split(",")
    w = worker(
        store, Server({LIB: [movie(OriginalTitle="Le Titre")]}), [LIB], monkeypatch
    )
    w.full_sync()
    (record,) = store.records(kind="Movie").values()
    assert record.item["OriginalTitle"] == "Le Titre"
    assert metadata.details(record.item, "", "key", LIB)["originaltitle"] == "Le Titre"


def test_a_library_listed_for_fewer_fields_is_listed_again_by_name(store, monkeypatch):
    """A catch-up fetches changed items alone, so rows filed from a listing
    that lacked a field would never get it: a synced library whose record
    differs from LISTING is listed by name at the next catch-up, and only a
    listing that published it records the new one. A library the server's
    views leave out meanwhile stays stale until one does."""
    from kofin.sync.backends.api import library
    from kofin.sync.backends.api.library import Library

    store.set_watermark(watermark="2026-10-08T00:00:00Z", enumerated=time.time())
    shows = {"Id": LIB2, "CollectionType": "tvshows", "Name": "Shows"}
    films = {"Id": LIB, "CollectionType": "movies", "Name": "Films"}

    def generation(views):
        server = Server({LIB: [movie()], LIB2: show_bundle()}, views=views)
        # Jellyfin's answer by id for a library its views leave out.
        server.gone = {LIB, LIB2} - {view["Id"] for view in views}
        w = worker(store, server, [LIB, LIB2], monkeypatch)
        monkeypatch.setattr(
            library.private, "get_sync", lambda: {"Whitelist": [LIB, LIB2]}
        )
        w.stale_listings = Library.stale_listings.__get__(w)
        ran = []
        listing = w.full_sync
        monkeypatch.setattr(
            w,
            "full_sync",
            lambda libraries=None: ran.append(sorted(libraries or []))
            or listing(libraries),
        )
        monkeypatch.setattr(w, "catch_up", lambda: ran.append("catch-up"))
        return w, ran

    # Both synced before the record existed; the shows are out of the views.
    w, ran = generation([films])
    w.refresh()
    assert ran == [sorted([LIB, LIB2]), "catch-up"]
    assert store.listings() == {LIB: library.LISTING}
    # The next catch-up tries the shows alone.
    w._catchup_due = 0.0
    w.refresh()
    assert ran[2:] == [[LIB2], "catch-up"]
    # Listed when the server shows them again, and recorded.
    w, ran = generation([films, shows])
    w.refresh()
    assert ran == [[LIB2], "catch-up"]
    assert store.listings() == {LIB: library.LISTING, LIB2: library.LISTING}
    # Nothing stale: a catch-up alone.
    w, ran = generation([films, shows])
    w.refresh()
    assert ran == ["catch-up"]
    # A record of fewer fields is stale again.
    store.remember_listing([LIB], library.LISTING.replace("OriginalTitle,", ""))
    w, ran = generation([films, shows])
    w.refresh()
    assert ran == [[LIB], "catch-up"]


def test_websocket_changes_fetch_known_items_and_defer_unknown_ones(store, monkeypatch):
    server = Server({LIB: [movie(), movie("b")]})
    store.publish([movie()], library=LIB)
    store.set_watermark(watermark="x", enumerated=time.time())
    w = worker(store, server, [LIB], monkeypatch)
    w._catchup_due = 10**9
    server.libraries[LIB][0]["Overview"] = "Fresh"
    w.command("changed", ["a", "b"])
    assert store.records(pinned=False)["a"].item["Overview"] == "Fresh"
    assert "b" not in store.records(pinned=False)
    assert w._catchup_due == 0
    w.command("userdata", [{"ItemId": "a", "Played": True, "PlayCount": 1}])
    assert store.records(pinned=False)["a"].item["UserData"]["PlayCount"] == 1
    w.command("removed", ["a"])
    assert store.state("a").operation == "remove"


def test_user_data_marked_unwatched_drops_the_last_played_date(store, monkeypatch):
    """The server leaves an empty field out of its user data, so an item
    marked unwatched arrives with no LastPlayedDate, and the date it had must
    not survive into the row (metadata.userdata clears Kodi's)."""
    from kofin.sync.backends.api import metadata

    played = movie(
        UserData={
            "ItemId": "a",
            "Played": True,
            "PlayCount": 4,
            "LastPlayedDate": "2026-11-27T13:04:46Z",
            "IsFavorite": True,
        }
    )
    store.publish([played], library=LIB)
    store.set_watermark(watermark="x", enumerated=time.time())
    w = worker(store, Server({LIB: [played]}), [LIB], monkeypatch)
    w._catchup_due = 10**9

    unwatched = {
        "ItemId": "a",
        "Played": False,
        "PlayCount": 0,
        "PlaybackPositionTicks": 0,
        "IsFavorite": True,
    }
    w.command("userdata", [unwatched])

    item = store.records(pinned=False)["a"].item
    assert item["UserData"] == unwatched
    assert metadata.userdata(item)["lastplayed"] == ""


def test_failed_event_or_local_delivery_cannot_starve_enumeration(store, monkeypatch):
    from kofin.sync.backends.api import library

    clock = [0.0]
    passes = []
    store.publish([movie(), movie("b")], library=LIB)
    store.set_watermark(watermark="x", enumerated=1.0)
    server = Server({LIB: [movie("c")]})
    w = worker(store, server, [LIB], monkeypatch)
    w._queue.put(("changed", ["a"]))
    w._queue.put(("removed", ["b"]))

    def missing(*args, **kwargs):
        raise OSError("item no longer available")

    server.items = missing
    monkeypatch.setattr(w, "flush_local", missing)

    def enumerate_all(libraries=None):
        passes.append(clock[0])
        assert store.state("b").operation == "remove"
        store.publish([movie("c")], library=LIB)

    monkeypatch.setattr(w, "full_sync", enumerate_all)
    monkeypatch.setattr(library.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(library.time, "time", lambda: 10**6)
    monkeypatch.setattr(
        library, "Native", lambda *args, **kwargs: SimpleNamespace(setup=lambda: None)
    )
    monkeypatch.setattr(w, "apply", lambda native: None)
    monkeypatch.setattr(library, "status", lambda *a, **k: None)
    monkeypatch.setattr(
        library.Credentials, "load", lambda: SimpleNamespace(server_id="s", user_id="u")
    )

    def wait(seconds):
        clock[0] += seconds
        assert clock[0] < 60, "worker failed to reach recovery"
        return bool(passes)

    w._stop_event = SimpleNamespace(is_set=lambda: False, wait=wait)
    w.stop_thread = False
    w.startup_done = False
    monkeypatch.setattr(
        library.xbmc,
        "Monitor",
        lambda: SimpleNamespace(abortRequested=lambda: False, waitForAbort=wait),
    )
    w.run()
    assert len(passes) == 1
    assert set(store.records(pinned=False)) == {"c"}


@pytest.mark.parametrize(
    "online, order",
    [(True, ["refresh", "apply"]), (False, ["apply", "refresh", "apply"])],
)
def test_the_catch_up_leads_the_pass_only_while_the_server_answers(
    store, monkeypatch, online, order
):
    """What an earlier session left pending and what the server has since
    are one pass when the catch-up goes first. Away from the server the
    pending work is applied before any stage that would wait on it."""
    from kofin.sync.backends.api import library

    calls = []
    w = worker(store, Server({LIB: []}), [LIB], monkeypatch)
    monkeypatch.setattr(library.state, "is_online", lambda: online)
    monkeypatch.setattr(w, "refresh", lambda: calls.append("refresh"))
    monkeypatch.setattr(w, "apply", lambda native: calls.append("apply"))
    monkeypatch.setattr(w, "playlists_pass", lambda: None)
    monkeypatch.setattr(
        library,
        "Native",
        lambda *args, **kwargs: SimpleNamespace(
            setup=lambda: None,
            restore_settings=lambda: None,
            refile_removed=lambda: False,
            settings_owed=False,
        ),
    )
    monkeypatch.setattr(library.api_playlists, "owed", lambda: False)
    monkeypatch.setattr(library, "status", lambda *a, **k: None)
    monkeypatch.setattr(
        library.Credentials, "load", lambda: SimpleNamespace(server_id="s", user_id="u")
    )
    w.stop_thread = False
    w.startup_done = False
    monkeypatch.setattr(
        library.xbmc,
        "Monitor",
        lambda: SimpleNamespace(
            abortRequested=lambda: False, waitForAbort=lambda seconds: True
        ),
    )

    w.run()

    assert calls == order


def _loop(store, monkeypatch, ticks, prepare=lambda w: None, on_tick=None):
    """Run the library loop for ``ticks`` waits from a settled start: listed,
    nothing pending, the catch-up half an hour off. Returns the worker and
    the ticks whose stages ran, counted at the first stage."""
    from kofin.sync.backends.api import library

    clock = [1000.0]
    store.set_watermark(watermark="x", enumerated=time.time())
    w = worker(store, Server({LIB: []}), [LIB], monkeypatch)
    w._catchup_due = clock[0] + library.CATCHUP_INTERVAL
    monkeypatch.setattr(library.private, "get_sync", lambda: {"Whitelist": [LIB]})
    lost: set = set()

    def refile_removed():
        lost.clear()
        return False

    w.native = SimpleNamespace(
        setup=lambda: None,
        restore_settings=lambda: None,
        refile_removed=refile_removed,
        bind_movie_folders=lambda: None,
        settings_owed=False,
        monitor=SimpleNamespace(lost=lost),
    )
    monkeypatch.setattr(library, "Native", lambda *args, **kwargs: w.native)
    monkeypatch.setattr(library.api_playlists, "owed", lambda: False)
    monkeypatch.setattr(library.time, "monotonic", lambda: clock[0])
    tick = [0]
    ran = []
    monkeypatch.setattr(w, "flush_local", lambda: ran.append(tick[0]))

    def stop_wait(seconds):
        clock[0] += seconds
        return False

    w._stop_event = SimpleNamespace(is_set=lambda: False, wait=stop_wait)
    prepare(w)

    def wait(seconds):
        clock[0] += seconds
        tick[0] += 1
        if on_tick is not None:
            on_tick(tick[0], w)
        return tick[0] >= ticks

    w.stop_thread = False
    w._run(SimpleNamespace(abortRequested=lambda: False, waitForAbort=wait))
    return w, ran


def test_a_settled_worker_runs_no_stage_until_something_is_due(store, monkeypatch):
    _, ran = _loop(store, monkeypatch, ticks=20)
    assert ran == [0]


@pytest.mark.parametrize(
    "arrive",
    [
        lambda w: w.userdata([{"ItemId": "z", "Played": True}]),
        lambda w: w.native.monitor.lost.add(("movie", 7)),
    ],
    ids=["event", "kodi-removal"],
)
def test_work_that_arrives_runs_the_stages_on_the_next_tick(store, monkeypatch, arrive):
    def on_tick(tick, w):
        if tick == 5:
            arrive(w)

    _, ran = _loop(store, monkeypatch, ticks=20, on_tick=on_tick)
    assert ran == [0, 5]


def test_a_playlist_the_websocket_names_runs_one_tick_and_no_catch_up(
    store, monkeypatch
):
    """An event naming a playlist this Kodi holds runs the stages once: the
    playlists stage writes it, and the thread waits idle again."""
    from kofin.sync.backends.api import library

    applied = []

    def prepare(w):
        monkeypatch.setattr(library.api_playlists, "kept", lambda: {"pl"})
        monkeypatch.setattr(
            library.api_playlists, "apply", lambda api, s, i: applied.append(i)
        )
        monkeypatch.setattr(w, "reconcile_subscriptions", lambda i="": None)

        def catch_up():
            raise AssertionError("a playlist this Kodi holds asks no catch-up")

        w.catch_up = catch_up

    def on_tick(tick, w):
        if tick == 5:
            w.updated(["pl"])

    _, ran = _loop(store, monkeypatch, ticks=20, prepare=prepare, on_tick=on_tick)
    assert ran == [0, 5]
    assert applied == ["pl"]


def test_a_pass_that_waits_for_its_retry_runs_no_stage_until_then(store, monkeypatch):
    """An event ends the wait of the tick that failed, and the ticks after it
    wait idle for the retry: what only a pass that ends well gets to is not
    due before it. The service has bound no movie folder yet, which it does
    with nothing pending."""
    store.publish([movie()], library=LIB)
    passes = []

    def prepare(w):
        waits = w._stop_event.wait

        def reconcile(repair=False):
            passes.append(len(passes))
            raise RuntimeError("stuck")

        def interrupted(seconds):
            if len(passes) == 1 and w._queue.empty():
                w.userdata([{"ItemId": "z", "Played": True}])
            return waits(seconds)

        w.native.reconcile = reconcile
        w._stop_event.wait = interrupted
        assert w._bindings_due == 0.0

    w, ran = _loop(store, monkeypatch, ticks=9, prepare=prepare)
    # Failed at 1000 s and waited a second of its five; the tick the event
    # started, half a second on, ran the stages, and the retry came at 1005.
    assert ran == [0, 1, 8]
    assert len(passes) == 2


def test_a_rebuilt_library_is_listed_once_its_rows_leave_though_the_pass_failed(
    store, monkeypatch
):
    """Nothing is listed while its rows are leaving, so the ticks wait for
    the pass; the pass that let them go can still fail on another item, and
    the wait after that is not the listing's."""
    from kofin.sync.backends.api import library

    monkeypatch.setattr(library.state, "is_online", lambda: True)
    store.publish([movie()], library=LIB)
    store.remember("a", store.state("a").desired, 1, {}, "Movie")
    store.publish([], library=LIB)
    store.publish([movie("stuck")], library=LIB2)
    passes, listed = [], []

    def prepare(w):
        waits = w._stop_event.wait
        w._rebuilding.add(LIB)
        w._full_due, w._catchup_due = True, 0.0

        def reconcile(repair=False):
            passes.append(library.time.monotonic())
            if len(passes) == 2:
                store.forget_many([("a", store.state("a").desired)])
            raise RuntimeError("stuck")

        def interrupted(seconds):
            if w._queue.empty():
                w.userdata([{"ItemId": "z", "Played": True}])
            return waits(seconds)

        w.native.reconcile = reconcile
        w._stop_event.wait = interrupted
        w.full_sync = lambda *a: listed.append(library.time.monotonic())

    w, ran = _loop(store, monkeypatch, ticks=16, prepare=prepare)
    # An event ends the second failure's wait after a second, and the pass is
    # not due again before 1015 s.
    assert passes == [1000.0, 1005.0]
    assert listed == [1006.5]
    assert not w._rebuilding and not w._full_due


def _owed(w, tried, away):
    """A listing asked for that fails for as long as ``away`` says."""
    from kofin.sync.backends.api import library

    def full_sync(*args):
        tried.append(library.time.monotonic())
        if away():
            raise RuntimeError("away")

    w._full_due, w._catchup_due = True, 0.0
    w.full_sync = full_sync


def test_a_listing_that_failed_waits_idle_for_its_retry(store, monkeypatch):
    """It is owed for as long as the server is away, and refresh tries it
    when the catch-up is due and no sooner."""
    tried: list = []
    w, ran = _loop(
        store,
        monkeypatch,
        ticks=60,
        prepare=lambda w: _owed(w, tried, lambda: True),
    )
    assert tried == [1000.0, 1030.0]
    # Each failure waits five seconds and a tick follows it; the ticks after
    # that run nothing.
    assert ran == [0, 1, 50, 51]
    assert w._full_due


def test_a_listing_that_is_owed_comes_as_soon_as_the_server_is_back(store, monkeypatch):
    tried: list = []
    back: list = []

    def on_tick(tick, w):
        if tick == 10:
            back.append(tick)
            w.enqueue_command("Reconnected")

    w, ran = _loop(
        store,
        monkeypatch,
        ticks=30,
        prepare=lambda w: _owed(w, tried, lambda: not back),
        on_tick=on_tick,
    )
    assert tried == [1000.0, 1010.0]
    assert ran == [0, 1, 10]
    assert not w._full_due


def test_a_settled_worker_catches_up_when_the_catch_up_is_due(store, monkeypatch):
    from kofin.sync.backends.api.library import CATCHUP_INTERVAL

    caught = []

    def prepare(w):
        w._catchup_due -= CATCHUP_INTERVAL - 5.0
        w.catch_up = lambda: caught.append(True)

    _, ran = _loop(store, monkeypatch, ticks=20, prepare=prepare)
    assert ran == [0, 10]
    assert caught == [True]


@pytest.mark.parametrize("write", ["local", "invalidate"])
def test_a_write_from_another_thread_runs_the_stages_on_the_next_tick(
    store, monkeypatch, write
):
    """An outbox edit (KodiUserData) and an invalidation (a download's
    badge) come from other threads, on a Store of their own."""
    import threading

    from kofin.sync.backends.api import store as store_module

    other = type(store)(store.namespace)

    def on_tick(tick, w):
        if tick == 5:
            if write == "local":
                writer = threading.Thread(target=other.local, args=("a", {"x": 1}))
            else:
                writer = threading.Thread(target=other.invalidate, args=(["a"],))
            writer.start()
            writer.join()

    _, ran = _loop(
        store,
        monkeypatch,
        ticks=20,
        prepare=lambda w: monkeypatch.setattr(store_module, "_wake", w.wake),
        on_tick=on_tick,
    )
    assert ran[:2] == [0, 5]


def test_the_library_thread_is_woken_by_writes_only_while_it_runs(store, monkeypatch):
    from kofin.sync.backends.api import library
    from kofin.sync.backends.api import store as store_module

    monkeypatch.setattr(store_module, "_wake", None)
    w = worker(store, Server({LIB: []}), [LIB], monkeypatch)
    seen = []
    monkeypatch.setattr(w, "_run", lambda monitor: seen.append(store_module._wake))
    w._bar = lambda: SimpleNamespace(finish=lambda: None)
    w.run()
    assert seen == [w.wake]
    assert store_module._wake is None
    # One still stopping leaves the next generation's wake in place.
    later = worker(store, Server({LIB: []}), [LIB], monkeypatch)
    store_module.wake_on_write(w.wake)
    store_module.wake_on_write(later.wake)
    store_module.stop_waking(w.wake)
    assert store_module._wake == later.wake
    # The thread's own writes are read by its own tick.
    monkeypatch.setattr(library.threading, "current_thread", lambda: w)
    w.wake()
    assert not w._woken.is_set()


def test_user_data_held_for_a_play_waits_idle_for_the_stop_and_the_grace(
    store, monkeypatch
):
    """The server's save at the start of a play comes back while the item
    plays, and is held until a grace after the stop."""
    from kofin.sync.backends.api.library import HELD_USERDATA_GRACE

    playing = [True]

    def prepare(w):
        w.player = SimpleNamespace(
            current_item=lambda: {"Id": "z"} if playing[0] else None,
            isPlayingVideo=lambda: playing[0],
        )

    def on_tick(tick, w):
        if tick == 3:
            w.userdata([{"ItemId": "z", "PlayCount": 6}])
        elif tick == 10:
            playing[0] = False

    w, ran = _loop(store, monkeypatch, ticks=60, prepare=prepare, on_tick=on_tick)
    assert ran == [0, 3, 10, 10 + int(HELD_USERDATA_GRACE / 0.5)]
    assert w._held_userdata == {}


@pytest.mark.parametrize("held", ["reload", "toast"])
def test_what_a_video_holds_back_runs_when_the_video_ends(store, monkeypatch, held):
    from kofin.sync.backends.api import announce, library

    playing = [True]
    reloaded = []
    monkeypatch.setattr(
        library.xbmc,
        "getCondVisibility",
        lambda flag: flag.startswith("Library.HasContent"),
    )
    monkeypatch.setattr(library.xbmc, "executebuiltin", reloaded.append)
    monkeypatch.setattr(announce.settings, "get_bool", lambda key: True)
    monkeypatch.setattr(announce.newcontent, "summarize", lambda entries: [])

    def prepare(w):
        w.player = SimpleNamespace(
            isPlayingVideo=lambda: playing[0], current_item=lambda: None
        )
        if held == "reload":
            w._reload_owed = {"Movie"}
        else:
            w.arrivals.backlog = [object()]

    def on_tick(tick, w):
        if tick == 5:
            playing[0] = False

    w, ran = _loop(store, monkeypatch, ticks=20, prepare=prepare, on_tick=on_tick)
    assert ran == [0, 5]
    assert not w._reload_owed and not w.arrivals.backlog
    assert reloaded == (["ReloadSkin()"] if held == "reload" else [])


def test_a_failed_song_claim_is_a_deadline_for_an_idle_worker(store, monkeypatch):
    w = worker(store, Server({LIB: []}), [LIB], monkeypatch)
    w._catchup_due = w._bindings_due = 10**9
    w._playlists_due = False
    w.arrivals.songs = {"s": LIB}
    w.arrivals.claim_retry_at = 500.0
    native = SimpleNamespace(settings_owed=False)
    assert w._idle_until(native) == 500.0


@pytest.mark.parametrize("owed", ["pending", "outbox"])
def test_a_stage_with_work_left_runs_on_every_tick(store, monkeypatch, owed):
    def prepare(w):
        if owed == "pending":
            store.publish([movie()], library=LIB)
            w.apply = lambda native: None
        else:
            store.local("a", {"playcount": 1})

    _, ran = _loop(store, monkeypatch, ticks=5, prepare=prepare)
    assert ran == [0, 1, 2, 3, 4]


def _settling(w, monkeypatch):
    """Whether the pass would wait now, with the settle as shipped."""
    from kofin.sync.backends.api import library

    monkeypatch.setattr(library, "PASS_SETTLE", 1.0)
    w._pending_since = None
    return w._settling()


def test_a_catch_up_is_no_change_for_the_pass_to_settle_for(store, monkeypatch):
    """The pass waits for more of a change an event or an edit published,
    since the server's echo can follow it. A catch-up is the server's answer
    as of one moment, its items and its user data alike, and the pass after
    it starts in the same tick."""
    from kofin.sync.backends.api.library import CATCHUP_OVERLAP
    from kofin.sync.changefeed import ChangeRecord, unix_to_watermark

    server = Server({LIB: [movie(), movie("b")]})
    store.publish([movie(), movie("b")], library=LIB)
    store.set_watermark(watermark=unix_to_watermark(500), enumerated=time.time())
    server.libraries[LIB][0]["Overview"] = "Edited"
    feed = Feed(
        [ChangeRecord("a", "Updated", library_ids=[LIB])],
        userdata=[{"ItemId": "b", "Played": True, "PlayCount": 1}],
        server_time=1200,
    )
    w = worker(store, server, [LIB], monkeypatch, feed=feed)

    w.catch_up()

    records = store.records(pinned=False)
    assert records["a"].item["Overview"] == "Edited"
    assert records["b"].item["UserData"]["PlayCount"] == 1
    assert store.watermark()[0] == unix_to_watermark(1200 - CATCHUP_OVERLAP)
    assert not _settling(w, monkeypatch)

    w.apply_userdata([{"ItemId": "b", "Played": False, "PlayCount": 0}])

    assert _settling(w, monkeypatch)


def test_a_catch_up_by_save_date_is_no_change_to_settle_for_either(store, monkeypatch):
    from kofin.sync.changefeed import unix_to_watermark

    server = Server({LIB: [movie(DateLastSaved="2026-10-09T00:00:00Z")]})
    store.publish([movie()], library=LIB)
    store.set_watermark(watermark=unix_to_watermark(500), enumerated=time.time())
    server.libraries[LIB][0]["Overview"] = "Edited"
    w = worker(store, server, [LIB], monkeypatch)

    w.catch_up()

    assert store.records(pinned=False)["a"].item["Overview"] == "Edited"
    assert not _settling(w, monkeypatch)


def test_a_complete_listing_is_no_change_to_settle_for(store, monkeypatch):
    server = Server({LIB: [movie(), movie("b")]})
    w = worker(store, server, [LIB], monkeypatch)

    w.full_sync()

    assert set(store.records(pinned=False)) == {"a", "b"}
    assert not _settling(w, monkeypatch)


def test_an_event_s_publish_is_still_a_change_to_settle_for(store, monkeypatch):
    store.publish([movie()], library=LIB)
    server = Server({LIB: [movie(Overview="Edited")]})
    w = worker(store, server, [LIB], monkeypatch)

    w.command("changed", ["a"])

    assert store.records(pinned=False)["a"].item["Overview"] == "Edited"
    assert _settling(w, monkeypatch)


def test_first_content_reloads_the_skin_once_per_kind_and_waits_for_playback(
    store, monkeypatch
):
    from kofin.sync.backends.api import library

    builtins = []
    monkeypatch.setattr(library.xbmc, "executebuiltin", builtins.append)
    monkeypatch.setattr(library.xbmc, "getCondVisibility", lambda _: True)
    monkeypatch.setattr(library.xbmc, "getLocalizedString", lambda _: "Done")
    monkeypatch.setattr(library, "status", lambda *a, **k: None)
    w = worker(store, Server({}), [LIB], monkeypatch)
    store.publish([movie()] + show_bundle(), library=LIB)
    playing = [True]
    w.player = SimpleNamespace(isPlayingVideo=lambda: playing[0])

    def import_movie(repair=False):
        store.remember("a", 1, 10, {}, "Movie")

    w.apply(SimpleNamespace(reconcile=import_movie))
    assert builtins == []
    playing[0] = False
    w.flush_pending_reload()
    assert builtins == ["ReloadSkin()"]

    def import_show(repair=False):
        store.remember(SHOW, 1, 11, {}, "Series")

    w.apply(SimpleNamespace(reconcile=import_show))
    assert builtins == ["ReloadSkin()", "ReloadSkin()"]
    store.publish([movie(Overview="x")] + show_bundle(), library=LIB)
    w.apply(SimpleNamespace(reconcile=lambda repair=False: None))
    assert builtins == ["ReloadSkin()", "ReloadSkin()"]


def test_libraries_selected_while_the_worker_was_off_are_enumerated(store, monkeypatch):
    from kofin.sync.backends.api import library

    server = Server({LIB: [movie()], LIB2: show_bundle()})
    store.set_watermark(watermark="2026-10-08T00:00:00Z", enumerated=time.time())
    w = worker(store, server, [LIB, LIB2], monkeypatch)
    monkeypatch.setattr(library.private, "get_sync", lambda: {"Whitelist": [LIB]})
    caught = []
    monkeypatch.setattr(w, "catch_up", lambda: caught.append(True))
    w.refresh()
    assert set(store.records(pinned=False)) == {SHOW, SHOW[:4] + "s1", "ea11", "ea12"}
    assert not caught
    monkeypatch.setattr(library.private, "get_sync", lambda: {"Whitelist": [LIB, LIB2]})
    w._catchup_due = 0
    w.refresh()
    assert caught == [True]


def test_a_selected_library_the_server_no_longer_lists_is_tried_once(
    store, monkeypatch
):
    from kofin.sync.backends.api import library

    server = Server({LIB: [movie()]})
    server.gone = {"9" * 32}  # Jellyfin answers 404 for a library that is gone
    store.set_watermark(watermark="2026-10-08T00:00:00Z", enumerated=time.time())
    w = worker(store, server, [LIB, "9" * 32], monkeypatch)
    monkeypatch.setattr(library.private, "get_sync", lambda: {"Whitelist": [LIB]})
    caught = []
    monkeypatch.setattr(w, "catch_up", lambda: caught.append(True))
    views = []
    original = server.views
    server.views = lambda **kwargs: views.append(True) or original(**kwargs)
    w.refresh()
    w._catchup_due = 0
    w.refresh()
    w.refresh()
    # One enumeration attempt for the vanished library, then the catch-up runs.
    assert len(views) == 1
    assert caught == [True]


def test_a_removed_collection_invalidates_its_members_on_every_path(store, monkeypatch):
    from kofin.sync.changefeed import ChangeRecord, unix_to_watermark

    server = Server({LIB: [movie(), movie("b")]})
    store.publish([movie(), movie("b"), boxset("box", "Pair", ["a", "b"])], library=LIB)
    store.remember("a", 1, 10, {}, "Movie")
    store.remember("b", 1, 11, {}, "Movie")
    store.set_watermark(watermark=unix_to_watermark(500), enumerated=time.time())
    w = worker(store, server, [LIB], monkeypatch)
    w.command("removed", ["box"])
    assert store.state("box").operation == "remove"
    assert {i.item_id for i, _, _ in store.pending()} >= {"a", "b"}
    store.publish([boxset("box", "Pair", ["a", "b"])], library=LIB)
    store.remember("a", 2, 10, {}, "Movie")
    store.remember("b", 2, 11, {}, "Movie")
    store.remember("box", 2, 5, {}, "BoxSet")
    w2 = worker(
        store,
        server,
        [LIB],
        monkeypatch,
        feed=Feed([ChangeRecord("box", "Removed")], server_time=900),
    )
    w2.catch_up()
    assert store.state("box").operation == "remove"
    assert {i.item_id for i, _, _ in store.pending()} >= {"a", "b"}


class PagedServer:
    """A listing of ``count`` movies served a page at a time, recording what
    was asked and how many requests were in flight at once."""

    user_id = "u"

    def __init__(self, count, log=None, tamper=None):
        import threading

        self.rows = [movie("m%04d" % n) for n in range(count)]
        self.log = log if log is not None else []
        # What was asked for without a field of it, and the most rows the
        # server hands out at once.
        self.bare = []
        self.cap = None
        self.tamper = tamper
        self.lock = threading.Lock()
        self.flying = 0
        self.widest = 0
        self.closed = 0

    def items(self, params, paced=False):
        import time

        assert paced
        with self.lock:
            self.flying += 1
            self.widest = max(self.widest, self.flying)
        try:
            time.sleep(0.01)
            start, limit = params["StartIndex"], params["Limit"]
            end = start + min(limit, self.cap or limit)
            reply = {
                "Items": [dict(r) for r in self.rows[start:end]],
                "TotalRecordCount": len(self.rows),
            }
            if params["Fields"] == "":
                self.bare.append((start, limit))
                return reply
            self.log.append(start)
            return self.tamper(start, reply) if self.tamper else reply
        finally:
            with self.lock:
                self.flying -= 1

    def close(self):
        self.closed += 1


def paged(monkeypatch, count, tamper=None, page=10):
    """A server and its clients; every page is asked for ``page`` long."""
    from kofin.sync.backends.api import library
    from kofin.sync.backends.api.pace import Bounds

    monkeypatch.setattr(library, "VIDEO", Bounds(page, page, page))
    log = []
    first = PagedServer(count, log, tamper)
    workers = []

    def factory():
        workers.append(PagedServer(count, log, tamper))
        return workers[-1]

    return first, workers, factory, log


def test_pages_after_the_first_are_fetched_side_by_side_in_listing_order(monkeypatch):
    """The rows are the listing's, in its order, whichever page answered
    first; no more than WIDEST requests fly at once and every worker's
    client is closed."""
    from kofin.sync.backends.api import library

    first, workers, factory, log = paged(monkeypatch, 95)
    progress = []
    rows = fetch_kind(
        first,
        LIB,
        "Movie",
        on_page=lambda done, total: progress.append((done, total)),
        api_factory=factory,
    )
    assert [r["Id"] for r in rows] == ["m%04d" % n for n in range(95)]
    assert sorted(log) == list(range(0, 95, 10))
    assert first.log[0] == 0
    assert 1 < len(workers) <= library.WIDEST
    assert max(w.widest for w in workers) == 1
    assert all(w.closed == 1 for w in workers)
    assert progress == [(n, 95) for n in list(range(10, 95, 10)) + [95]]


def test_a_short_page_fails_a_side_by_side_enumeration(monkeypatch):
    def drop_one(start, reply):
        if start == 40:
            reply["Items"].pop()
        return reply

    first, workers, factory, _ = paged(monkeypatch, 95, drop_one)
    with pytest.raises(ValueError, match="short Movie page"):
        fetch_kind(first, LIB, "Movie", api_factory=factory)
    assert all(w.closed == 1 for w in workers)


def test_a_moving_total_fails_a_side_by_side_enumeration(monkeypatch):
    def grow(start, reply):
        if start == 60:
            reply["TotalRecordCount"] += 1
        return reply

    first, _, factory, _ = paged(monkeypatch, 95, grow)
    with pytest.raises(ValueError, match="listing changed"):
        fetch_kind(first, LIB, "Movie", api_factory=factory)


def test_a_duplicate_across_pages_fails_a_side_by_side_enumeration(monkeypatch):
    def repeat(start, reply):
        if start == 30:
            reply["Items"][0]["Id"] = "m0001"
        return reply

    first, _, factory, _ = paged(monkeypatch, 95, repeat)
    with pytest.raises(ValueError, match="invalid or duplicate"):
        fetch_kind(first, LIB, "Movie", api_factory=factory)


def test_a_page_client_of_another_account_fails_the_enumeration(monkeypatch):
    """The factory reads the stored credentials when it is called, so a
    sign-in changed mid-enumeration makes the later page clients another
    user's, whose pages have the same totals and that user's play state;
    they are never filed under the account the first page was asked as."""
    first, workers, factory, log = paged(monkeypatch, 95)

    def other_account():
        client = factory()
        client.user_id = "someone-else"
        return client

    with pytest.raises(ValueError, match="account changed during Movie"):
        fetch_kind(first, LIB, "Movie", api_factory=other_account)
    assert log == [0]  # no page was asked as the other account
    assert workers and all(w.closed == 1 for w in workers)


def test_a_server_that_caps_its_pages_is_asked_for_no_more(monkeypatch):
    """A first page shorter than was asked for is the most the server hands
    out at once: the pages after it are that long."""

    def capped(start, reply):
        reply["Items"] = reply["Items"][:7]
        return reply

    first, workers, factory, log = paged(monkeypatch, 40, capped)
    rows = fetch_kind(first, LIB, "Movie", api_factory=factory)
    assert [r["Id"] for r in rows] == ["m%04d" % n for n in range(40)]
    assert sorted(log) == list(range(0, 40, 7))


def test_a_cap_above_the_first_page_is_found_by_a_later_one(monkeypatch):
    """Pages grow: the server hands out fifteen, and the first asks for ten."""
    from kofin.sync.backends.api import library
    from kofin.sync.backends.api.pace import Bounds

    def capped(start, reply):
        reply["Items"] = reply["Items"][:15]
        return reply

    first, _, factory, log = paged(monkeypatch, 200, capped)
    monkeypatch.setattr(library, "VIDEO", Bounds(10, 5, 40))
    rows = fetch_kind(first, LIB, "Movie", api_factory=factory)
    assert [r["Id"] for r in rows] == ["m%04d" % n for n in range(200)]
    assert len(log) == len(set(log))


def test_a_listing_of_one_page_needs_no_second_client(monkeypatch):
    first, workers, factory, log = paged(monkeypatch, 10)
    assert len(fetch_kind(first, LIB, "Movie", api_factory=factory)) == 10
    assert not workers and log == [0]


def test_a_listing_that_ends_early_proves_nothing(monkeypatch):
    """What it does not name is removed, so the count is the last word."""
    from kofin.sync.backends.api import library

    server, _, _, _ = paged(monkeypatch, 40)
    walk = library.walk
    monkeypatch.setattr(
        library, "walk", lambda *a, **k: (p for p in walk(*a, **k) if p.page.start < 30)
    )
    with pytest.raises(ValueError, match="incomplete Movie listing"):
        fetch_kind(server, LIB, "Movie")


def test_a_page_is_on_its_way_while_the_items_of_the_last_are_taken(monkeypatch):
    """One at a time as well: a slow device unpacks a page while the server
    makes the next."""
    from kofin.sync.backends.api.pace import Bounds, Pace

    first, workers, factory, log = paged(monkeypatch, 40)
    seen = []

    def taken(fetched, total):
        end = time.monotonic() + 5
        while len(log) < min(4, fetched // 10 + 1) and time.monotonic() < end:
            time.sleep(0.001)
        seen.append(len(log))

    pacing = Pace(Bounds(10, 10, 10), widest=1)
    rows = fetch_kind(
        first, LIB, "Movie", on_page=taken, api_factory=factory, pace=pacing
    )
    assert len(rows) == 40 and seen == [2, 3, 4, 4]
    assert len(workers) == 1 and workers[0].widest == 1


def _dropping(server, start):
    """``server`` goes away once, at the first page that would hold row
    ``start``."""
    from kofin.core.http import ServerUnreachable

    gone = []

    def drop(at, reply):
        if not gone and at <= start < at + len(reply["Items"]):
            gone.append(at)
            raise ServerUnreachable("GET /Items: no route")
        return reply

    server.tamper = drop


def test_a_failed_listing_goes_on_from_where_it_stopped(monkeypatch):
    from kofin.sync.backends.api.library import Listing, ListingStopped

    server, _, _, log = paged(monkeypatch, 95)
    _dropping(server, 55)
    listing = Listing(1)
    with pytest.raises(ListingStopped, match="Movie listing stopped at 50 of 95"):
        fetch_kind(server, LIB, "Movie", listing=listing)
    assert len(listing.rows) == 50
    log.clear()
    progress = []
    rows = fetch_kind(
        server,
        LIB,
        "Movie",
        listing=listing,
        on_page=lambda done, total: progress.append(done),
    )
    assert [r["Id"] for r in rows] == ["m%04d" % n for n in range(95)]
    assert server.bare == [(0, 50)]
    assert log == [50, 60, 70, 80, 90]
    assert progress == [50, 60, 70, 80, 90, 95]


@pytest.mark.parametrize("rows", [1, 2])
def test_a_listing_of_a_row_or_two_is_gone_on_with(monkeypatch, rows):
    from kofin.sync.backends.api.library import Listing

    server, _, _, log = paged(monkeypatch, rows)
    listing = Listing(1)
    first = list(fetch_kind(server, LIB, "Movie", listing=listing))
    log.clear()
    assert fetch_kind(server, LIB, "Movie", listing=listing) == first
    assert log == []


@pytest.mark.parametrize(
    "gone, added",
    [
        ([3], []),
        ([3], [40]),
        ([3], [40, 41]),
        # Both ahead of the last row it holds, which stays where it was.
        ([3], [5]),
        ([0], [0]),
        ([], [40]),
    ],
)
def test_a_listing_that_moved_while_it_waited_starts_again(monkeypatch, gone, added):
    """One deleted and one added leave the total alone, and the last row held
    as well where both sort before it. An account's rights that changed do the
    same, with nothing saved on the server."""
    from kofin.sync.backends.api.library import Listing, ListingStopped

    server, _, _, log = paged(monkeypatch, 40)
    _dropping(server, 25)
    listing = Listing(1)
    with pytest.raises(ListingStopped):
        fetch_kind(server, LIB, "Movie", listing=listing)
    for at in gone:
        del server.rows[at]
    for at in added:
        server.rows.insert(at, movie("new%d" % at))
    log.clear()
    rows = fetch_kind(server, LIB, "Movie", listing=listing)
    assert [r["Id"] for r in rows] == [r["Id"] for r in server.rows]
    assert log[0] == 0


@pytest.mark.parametrize("side_by_side", [False, True])
def test_a_listing_gone_on_with_has_the_user_data_of_now(monkeypatch, side_by_side):
    """Played on another device, or here, while it waited: neither is a save
    on the server, and the row it holds is older than what Kodi shows."""
    from kofin.sync.backends.api import library
    from kofin.sync.backends.api.pace import Bounds

    monkeypatch.setattr(library, "HELD", Bounds(15, 15, 15))
    server, workers, factory, log = paged(monkeypatch, 60)
    _dropping(server, 45)
    listing = library.Listing(1)
    with pytest.raises(library.ListingStopped):
        fetch_kind(server, LIB, "Movie", listing=listing)
    held = len(listing.rows)
    for at in (2, 31, 50):
        server.rows[at] = movie("m%04d" % at, UserData={"Played": True, "PlayCount": 1})
    log.clear()

    def another():
        client = factory()
        client.rows = server.rows
        return client

    rows = fetch_kind(
        server,
        LIB,
        "Movie",
        listing=listing,
        api_factory=another if side_by_side else None,
    )
    assert [r["Id"] for r in rows] == ["m%04d" % n for n in range(60)]
    assert [n for n, r in enumerate(rows) if r["UserData"]["Played"]] == [2, 31, 50]
    asked = sorted(server.bare + [page for w in workers for page in w.bare])
    assert asked == [(0, 15), (15, 15), (30, 10)]
    assert sorted(log) == [40, 50] and held == 40


def test_the_rows_held_are_checked_in_pages_the_server_hands_out(monkeypatch):
    from kofin.sync.backends.api.library import Listing, ListingStopped

    server, _, _, log = paged(monkeypatch, 40)
    server.cap = 7
    _dropping(server, 25)
    listing = Listing(1)
    with pytest.raises(ListingStopped, match="stopped at 21 of 40"):
        fetch_kind(server, LIB, "Movie", listing=listing)
    log.clear()
    rows = fetch_kind(server, LIB, "Movie", listing=listing)
    assert [r["Id"] for r in rows] == ["m%04d" % n for n in range(40)]
    assert server.bare == [(0, 21), (7, 7), (14, 7)]
    assert log[0] == 21


def test_a_page_of_the_rows_held_cut_short_proves_nothing(monkeypatch):
    """Rows nobody compared are not taken for rows that are there still."""
    from kofin.sync.backends.api import library
    from kofin.sync.backends.api.pace import Bounds

    monkeypatch.setattr(library, "HELD", Bounds(10, 10, 10))
    server, _, _, log = paged(monkeypatch, 40)
    _dropping(server, 35)
    listing = library.Listing(1)
    with pytest.raises(library.ListingStopped):
        fetch_kind(server, LIB, "Movie", listing=listing)
    real = server.items

    def items(params, paced=False):
        reply = real(params, paced=paced)
        if params["Fields"] == "" and params["StartIndex"] == 10:
            reply["Items"] = reply["Items"][:4]
        return reply

    server.items = items
    log.clear()
    assert len(fetch_kind(server, LIB, "Movie", listing=listing)) == 40
    assert log[0] == 0


def test_a_listing_that_contradicts_itself_is_not_gone_on_with(monkeypatch):
    from kofin.sync.backends.api.library import Listing

    def repeat(start, reply):
        if start == 30:
            reply["Items"][0]["Id"] = "m0001"
        return reply

    server, _, _, _ = paged(monkeypatch, 95, repeat)
    listing = Listing(1)
    with pytest.raises(ValueError):
        fetch_kind(server, LIB, "Movie", listing=listing)
    assert not listing.rows and not listing.seen


def test_extras_attached_before_a_listing_stopped_are_not_asked_for_again(monkeypatch):
    from kofin.core.http import ServerUnreachable
    from kofin.sync.backends.api.library import Listing, ListingStopped

    server, _, _, _ = paged(monkeypatch, 3)
    for row in server.rows:
        row["SpecialFeatureCount"] = 1
    asked = []

    def features(item_id):
        asked.append(item_id)
        if len(asked) == 2:
            raise ServerUnreachable("no route")
        return [{"Id": "x" + item_id, "Name": "Extra"}]

    server.special_features = features
    listing = Listing(1)
    with pytest.raises(ListingStopped):
        fetch_kind(server, LIB, "Movie", listing=listing)
    rows = fetch_kind(server, LIB, "Movie", listing=listing)
    assert asked == ["m0000", "m0001", "m0001", "m0002"]
    assert all(len(row["SpecialFeatures"]) == 1 for row in rows)


def _gone_at(server, library, kind):
    """``server`` goes away once, when asked for ``kind`` in ``library``."""
    from kofin.core.http import ServerUnreachable

    asked, gone, real = [], [], server.items

    def items(params, paced=False):
        asked.append((params.get("ParentId"), params.get("IncludeItemTypes"), params))
        if not gone and asked[-1][:2] == (library, kind):
            gone.append(1)
            raise ServerUnreachable("no route")
        return real(params)

    server.items = items
    return asked


def test_a_failed_enumeration_keeps_the_libraries_it_had_listed(store, monkeypatch):
    """The next try asks for no row of them, and the change feed is read from
    before the first of them."""
    from kofin.sync.backends.api import library
    from kofin.sync.changefeed import unix_to_watermark

    server = Server({LIB: [movie("m%d" % n) for n in range(30)], LIB2: show_bundle()})
    asked = _gone_at(server, LIB2, "Episode")
    w = worker(store, server, [LIB, LIB2], monkeypatch)
    clock = iter([1000, 5000])
    monkeypatch.setattr(w, "_server_now", lambda: next(clock), raising=False)
    with pytest.raises(library.ListingStopped):
        w.full_sync()
    assert not store.records(pinned=False)
    asked.clear()
    w.full_sync()
    movies = [p for lib, kind, p in asked if (lib, kind) == (LIB, "Movie")]
    assert [(p["Fields"], p["Limit"]) for p in movies] == [("", 30)]
    assert len(store.records(pinned=False)) == 30 + len(show_bundle())
    assert store.watermark()[0] == unix_to_watermark(1000)
    assert not w._listings


def test_what_a_failed_enumeration_listed_is_let_go_after_an_hour(store, monkeypatch):
    from kofin.sync.backends.api import library

    # The next try comes while it is still there, however long it waits.
    assert library.LISTING_KEPT >= 2 * library.RETRY_MAX
    server = Server({LIB: [movie("m%d" % n) for n in range(30)], LIB2: show_bundle()})
    asked = _gone_at(server, LIB2, "Episode")
    w = worker(store, server, [LIB, LIB2], monkeypatch)
    with pytest.raises(library.ListingStopped):
        w.full_sync()
    now = time.time()
    monkeypatch.setattr(library.time, "time", lambda: now + library.LISTING_KEPT + 60)
    asked.clear()
    w.full_sync()
    movies = [p for lib, kind, p in asked if (lib, kind) == (LIB, "Movie")]
    assert movies[0]["StartIndex"] == 0


@pytest.mark.parametrize("named", [LIB2, "unknown"])
def test_a_listing_that_waits_outlasts_another_librarys(store, monkeypatch, named):
    """One that failed is its library's alone to go on with or give up."""
    from kofin.sync.backends.api import library

    server = Server({LIB: [movie("m%d" % n) for n in range(30)], LIB2: show_bundle()})
    _gone_at(server, LIB, "Movie")
    w = worker(store, server, [LIB, LIB2], monkeypatch)
    w._listings[(LIB, "Movie")] = kept = library.Listing(1)
    with pytest.raises(library.ListingStopped):
        w.full_sync([LIB])
    w.full_sync([named])
    assert w._listings == {(LIB, "Movie"): kept}
    w.full_sync([LIB])
    assert not w._listings and len(store.records(library=LIB)) == 30


def test_a_library_deselected_while_its_listing_waits_is_forgotten(store, monkeypatch):
    from kofin.sync.backends.api import library

    server = Server({LIB: [movie("m%d" % n) for n in range(3)], LIB2: show_bundle()})
    _gone_at(server, LIB2, "Episode")
    w = worker(store, server, [LIB, LIB2], monkeypatch)
    w.publish_selection = lambda: None
    with pytest.raises(library.ListingStopped):
        w.full_sync()
    assert {key[0] for key in w._listings} == {LIB, LIB2}
    w.drop_libraries([LIB])
    assert {key[0] for key in w._listings} == {LIB2}


def test_one_library_listed_late_has_the_feed_read_again_from_its_first_page(
    store, monkeypatch
):
    """A catch-up in between has read past a change to what was listed."""
    from kofin.sync.backends.api import library
    from kofin.sync.changefeed import unix_to_watermark

    server = Server({LIB: [movie()], LIB2: show_bundle()})
    _gone_at(server, LIB2, "Episode")
    w = worker(store, server, [LIB, LIB2], monkeypatch)
    store.set_watermark(watermark=unix_to_watermark(900), enumerated=1.0)
    clock = iter([1000, 5000])
    monkeypatch.setattr(w, "_server_now", lambda: next(clock), raising=False)
    with pytest.raises(library.ListingStopped):
        w.full_sync([LIB2])
    store.set_watermark(watermark=unix_to_watermark(4000))
    w.full_sync([LIB2])
    assert store.watermark()[0] == unix_to_watermark(1000)


def test_a_listing_that_got_further_has_the_waits_start_over(store, monkeypatch):
    """A command's failure reads the same however far its listing got, and
    the outbox may have failed for as long as the server was away. One that
    got no further than a try before it waits on."""
    from kofin.sync.backends.api import library

    w = worker(store, Server({LIB: [movie()]}), [LIB], monkeypatch)
    w._listings[(LIB, "Movie")] = listing = library.Listing(1)

    def wait_after(rows):
        listing.rows = [{}] * rows
        w._note_work_failure(RuntimeError("API video commands remain pending"))
        return w._work_delay

    for _ in range(4):
        w._note_work_failure(OSError("outbox"))
    assert [wait_after(n) for n in (0, 25, 25, 25, 10, 26)] == [40, 5, 10, 20, 40, 5]


@pytest.mark.parametrize("command", ["RefreshItems", "changed"])
def test_a_newer_answer_takes_the_place_of_the_row_a_listing_holds(
    store, monkeypatch, command
):
    """Published while the listing waited, by a viewer's Refresh of what the
    server corrected without a word or by an event: the row it was given
    before that would undo it, and no catch-up need bring it back."""
    from kofin.sync.backends.api import library

    server = Server({LIB: [movie(), movie("b")], LIB2: show_bundle()})
    w = worker(store, server, [LIB, LIB2], monkeypatch)
    w.full_sync()
    _gone_at(server, LIB2, "Episode")
    with pytest.raises(library.ListingStopped):
        w.full_sync()
    server.libraries[LIB][1]["Overview"] = "Corrected"
    w.command(command, {"Id": "b"} if command == "RefreshItems" else ["b"])
    assert store.item("b")["Overview"] == "Corrected"
    w.full_sync()
    assert store.item("b")["Overview"] == "Corrected"
    assert store.item("a")["Overview"] == "Original"


@pytest.mark.parametrize("failed", [True, False])
@pytest.mark.parametrize("named", [True, False])
def test_the_change_feed_follows_a_listing_gone_on_with_at_once(
    store, monkeypatch, failed, named
):
    """An edit made while the server was out of reach: nothing brought it, and
    the row held is from before."""
    from kofin.sync.backends.api import library

    server = Server({LIB: [movie()], LIB2: show_bundle()})
    w = worker(store, server, [LIB, LIB2], monkeypatch)
    _whitelist(monkeypatch)
    caught_up = []
    w.catch_up = lambda: caught_up.append(len(store.records(pinned=False)))
    if named:
        store.set_watermark(watermark="2026-01-01T00:00:00Z", enumerated=time.time())

    def tick():
        w._full_due = not named
        w._catchup_due = time.monotonic() + 999 if named else 0.0
        if named:
            w.command("SyncLibrary", {"Id": "%s,%s" % (LIB, LIB2)})
        w.refresh()

    if failed:
        _gone_at(server, LIB2, "Episode")
        with pytest.raises(library.ListingStopped):
            tick()
        assert not caught_up and not store.records(pinned=False)
    tick()
    everything = 1 + len(show_bundle())
    assert len(store.records(pinned=False)) == everything
    assert caught_up == ([everything] if failed else [])


def test_a_library_selected_while_no_worker_ran_is_listed_until_it_is_there(
    store, monkeypatch
):
    """A listing that stops is gone on with in the next tick, as the command
    that the setting change would have sent, and the catch-up still runs."""
    from kofin.sync.backends.api import library

    server = Server({LIB: [movie()], LIB2: show_bundle()})
    asked = _gone_at(server, LIB2, "Episode")
    w = worker(store, server, [LIB, LIB2], monkeypatch)
    _whitelist(monkeypatch, LIB)
    caught_up = []
    w.catch_up = lambda: caught_up.append(True)
    store.set_watermark(watermark="2026-01-01T00:00:00Z", enumerated=time.time())
    with pytest.raises(library.ListingStopped):
        w.refresh()
    w._catchup_due = 0.0
    w.refresh()
    assert caught_up and not store.records(library=LIB2)
    asked.clear()
    w.commands()
    assert len(store.records(library=LIB2)) == len(show_bundle())
    # What it had listed before it stopped is only looked at again.
    shows = [params for _, kind, params in asked if kind == "Series"]
    assert [params["Fields"] for params in shows] == [""]
    assert w._queue.empty()


def test_a_library_a_command_is_to_list_is_left_to_it(store, monkeypatch):
    """Chosen in the settings, it is in the selection and not synced while
    its command waits for the next try. Taken for one nobody heard of, it was
    asked for again at once, and listed twice when the server was back."""
    server = Server({LIB: [movie()], LIB2: show_bundle()})
    asked = _gone_at(server, LIB2, "Episode")
    w = worker(store, server, [LIB, LIB2], monkeypatch)
    _whitelist(monkeypatch, LIB)
    w.catch_up = lambda: None
    store.set_watermark(watermark="2026-01-01T00:00:00Z", enumerated=time.time())
    w.enqueue_command("SyncLibrary", {"Id": LIB2})
    w.refresh()
    assert not asked
    with pytest.raises(RuntimeError, match="commands remain pending"):
        w.commands()
    asked.clear()
    w._catchup_due = 0.0
    w.refresh()
    assert not asked and w._queue.qsize() == 1
    w.commands()
    w.refresh()
    assert len(store.records(library=LIB2)) == len(show_bundle())
    assert len([kind for _, kind, _ in asked if kind == "Episode"]) == 1
    assert w._queue.empty()


def _whitelist(monkeypatch, *libraries):
    from kofin.sync.backends.api import library

    state = {"Whitelist": list(libraries)}
    monkeypatch.setattr(library.private, "get_sync", lambda: state)
    monkeypatch.setattr(
        library.private,
        "save_sync",
        lambda new: state.update(Whitelist=list(new["Whitelist"])),
    )
    return state


def _filed(store, monkeypatch, server, *libraries):
    """Libraries enumerated and with a native row for every item, as a
    profile an earlier build imported has them: no scanner format on record."""
    from kofin.sync import private

    w = worker(store, server, list(libraries), monkeypatch)
    state = _whitelist(monkeypatch)
    w.full_sync()
    for number, (item_id, record) in enumerate(store.records(pinned=False).items()):
        store.remember(item_id, record.generation, number + 1, {}, record.kind)
    with private.Database() as db:
        db.cursor.execute("DELETE FROM api_library")
    w._full_due = w._repair = False
    return w, state


def _pending(store):
    return {item_id: operation for item_id, _, operation, _ in store.pending_work()}


def test_a_repair_rebuilds_a_video_library_filed_under_an_older_scanner_format(
    store, monkeypatch
):
    """Streams have no setter, so a row filed without them gets them only by
    being filed again, and nothing but the viewer's own repair may take a
    library out of Kodi to do it."""
    from kofin.sync.backends.api import capabilities, metadata

    monkeypatch.setattr(capabilities, "features", lambda: capabilities.ALL)
    server = Server({LIB: [movie(), movie("b")], LIB2: show_bundle()})
    w, state = _filed(store, monkeypatch, server, LIB, LIB2)
    assert store.scanner_format(LIB) == 1
    enumerations = []
    full_sync = w.full_sync
    monkeypatch.setattr(w, "full_sync", lambda *a: enumerations.append(a))
    monkeypatch.setattr(w, "catch_up", lambda: enumerations.append("catch-up"))

    w.command("RepairLibrary", {"Id": LIB})
    assert {i: e.library for i, e in store.tombstones().items()} == {"a": LIB, "b": LIB}
    assert state["Whitelist"] == [LIB2]
    assert w._rebuilding == {LIB} and w._full_due
    # Its first pass only removes; the repair is the pass after the listing.
    assert not w._repair
    # Listed while its rows are still in Kodi, it would be compared with them.
    w.refresh()
    assert enumerations == []
    store.forget_many([(i, store.state(i).desired) for i in ("a", "b")])
    assert not store.has_rows(LIB)
    w.refresh()
    assert enumerations == [()] and not w._rebuilding

    monkeypatch.setattr(w, "full_sync", full_sync)
    w.full_sync()
    assert sorted(state["Whitelist"]) == sorted([LIB, LIB2])
    assert store.scanner_format(LIB) == metadata.SCANNER_FORMAT
    pending = _pending(store)
    assert pending["a"] == pending["b"] == "upsert"
    # The shows were not picked and are as they were.
    assert store.scanner_format(LIB2) == 1 and store.has_rows(LIB2)
    # Once rebuilt, a repair of it is the comparison it always was.
    w._full_due = w._repair = False
    w.command("RepairLibrary", {"Id": LIB})
    assert store.tombstones() == {} and w._repair and not w._rebuilding


def test_a_rebuild_outlives_the_service_and_a_listing_asked_for_by_name(
    store, monkeypatch
):
    """The removal is minutes long. Listed before its old rows have left, by
    a restarted service or by a SyncLibrary for it, the library would be
    compared with those rows and the repair would have rebuilt nothing."""
    server = Server({LIB: [movie(), movie("b")], LIB2: show_bundle()})
    w, state = _filed(store, monkeypatch, server, LIB, LIB2)
    w.command("RepairLibrary", {"Id": LIB})
    assert store.rebuilding() == [LIB]

    # Asked for by name while its rows are still in Kodi.
    w.command("SyncLibrary", {"Id": LIB})
    assert _pending(store) == {"a": "remove", "b": "remove"}
    assert state["Whitelist"] == [LIB2]

    # A service started during the removal knows of the rebuild.
    again = worker(store, server, [LIB, LIB2], monkeypatch)
    _whitelist(monkeypatch, LIB2)
    again._rebuilding.update(store.rebuilding())
    enumerations = []
    monkeypatch.setattr(again, "full_sync", lambda *a: enumerations.append(a))
    again.refresh()
    assert enumerations == [] and again._rebuilding == {LIB}
    store.forget_many([(i, store.state(i).desired) for i in ("a", "b")])
    again.refresh()
    assert enumerations and not again._rebuilding


def test_a_rebuild_stopped_before_its_tombstones_leaves_the_library_listed(
    store, monkeypatch
):
    """The whitelist is written before the rows are tombstoned, so a service
    killed between the two leaves the rows in place and the library to be
    listed again."""
    from kofin.sync.backends.api import metadata

    server = Server({LIB: [movie(), movie("b")], LIB2: show_bundle()})
    w, state = _filed(store, monkeypatch, server, LIB, LIB2)
    publish = store.publish

    def killed(*args, **kwargs):
        raise InterruptedError

    monkeypatch.setattr(store, "publish", killed)
    with pytest.raises(InterruptedError):
        w.command("RepairLibrary", {"Id": LIB})
    assert state["Whitelist"] == [LIB2] and store.tombstones() == {}
    assert store.rebuilding() == [LIB]

    # The service after it: nothing is leaving, so nothing is waited for,
    # and the library is one that is selected and not synced.
    monkeypatch.setattr(store, "publish", publish)
    again = worker(store, server, [LIB, LIB2], monkeypatch)
    _whitelist(monkeypatch, LIB2)
    again._rebuilding.update(store.rebuilding())
    enumerations = []
    monkeypatch.setattr(again, "full_sync", lambda *a: enumerations.append(a))
    again.refresh()
    assert enumerations and not again._rebuilding
    # It has the rows it had, and still asks for the repair that did not run.
    assert store.has_rows(LIB)
    assert store.scanner_format(LIB) < metadata.SCANNER_FORMAT


def test_a_repair_with_no_library_named_rebuilds_every_stale_video_library(
    store, monkeypatch
):
    music = "c" * 32
    server = Server(
        {LIB: [movie()], LIB2: show_bundle(), music: []},
        views=[
            {"Id": LIB, "CollectionType": "movies", "Name": "Films"},
            {"Id": LIB2, "CollectionType": "tvshows", "Name": "Shows"},
            {"Id": music, "CollectionType": "music", "Name": "Music"},
        ],
    )
    w, state = _filed(store, monkeypatch, server, LIB, LIB2, music)
    w.command("RepairLibrary", {})
    assert w._rebuilding == {LIB, LIB2}
    # A music library has no such rows and stays where it is.
    assert state["Whitelist"] == [music]


def test_a_library_is_recorded_under_the_format_its_rows_are_filed_with(
    store, monkeypatch
):
    from kofin.sync import private
    from kofin.sync.backends.api import capabilities, metadata

    monkeypatch.setattr(capabilities, "features", lambda: capabilities.ALL)
    server = Server({LIB: [movie()], LIB2: show_bundle()})
    w = worker(store, server, [LIB], monkeypatch)
    state = _whitelist(monkeypatch)
    w.full_sync()
    assert store.scanner_format(LIB) == metadata.SCANNER_FORMAT
    # Deselected and selected again before its rows had left: they are the
    # rows of whatever build filed them, and the record must not say more.
    record = store.records(pinned=False)["a"]
    store.remember("a", record.generation, 1, {}, "Movie")
    with private.Database() as db:
        db.cursor.execute("DELETE FROM api_library")
    state["Whitelist"] = []
    w.full_sync()
    assert state["Whitelist"] == [LIB] and store.scanner_format(LIB) == 1


def _user_data(store, item_id):
    return store.item(item_id).get("UserData") or {}


def test_the_server_user_data_of_the_playing_item_waits_for_its_stop(
    store, monkeypatch
):
    """The server counts a play when it starts. Written to Kodi then, the
    count would be added to again by Kodi's own player at the end: one play,
    two counts."""
    from kofin.sync.backends.api import library

    store.publish([movie(UserData={}), movie("b", UserData={})], library=LIB)
    w = worker(store, Server({LIB: [movie(), movie("b")]}), [LIB], monkeypatch)
    playing = [{"Id": "a"}]
    w.player = SimpleNamespace(current_item=lambda: playing[0])
    clock = [1000.0]
    monkeypatch.setattr(library.time, "monotonic", lambda: clock[0])

    w.command("userdata", [{"ItemId": "a", "Played": True, "PlayCount": 1}])
    w.command("userdata", [{"ItemId": "b", "Played": True, "PlayCount": 1}])
    assert not _user_data(store, "a").get("Played")
    # What is not playing here is merged as it arrives.
    assert _user_data(store, "b")["Played"]
    # Progress reports replace the entry held, and nothing is applied
    # however long the playback lasts.
    w.command("userdata", [{"ItemId": "a", "Played": True, "PlayCount": 1, "X": 1}])
    clock[0] += 3600
    w.release_userdata()
    assert not _user_data(store, "a").get("Played") and list(w._held_userdata) == ["a"]

    # The stop: the server's own entry for it is applied and nothing is held.
    playing[0] = None
    w.command("userdata", [{"ItemId": "a", "Played": True, "PlayCount": 2}])
    assert _user_data(store, "a")["PlayCount"] == 2
    assert w._held_userdata == {}


def _played_here(store, monkeypatch, items):
    """A worker, a player that can be told what plays, and a clock."""
    from kofin.sync.backends.api import library

    server = Server({LIB: items})
    store.publish([dict(item, UserData={}) for item in items], library=LIB)
    w = worker(store, server, [LIB], monkeypatch)
    playing = [None]
    w.player = SimpleNamespace(current_item=lambda: playing[0])
    clock = [1000.0]
    monkeypatch.setattr(library.time, "monotonic", lambda: clock[0])
    return w, server, playing, clock


def test_what_a_play_made_of_an_item_is_asked_of_the_server_after_the_stop(
    store, monkeypatch
):
    """The last entry heard may be a progress report, and the one the stop
    sent may never arrive: applied as it stood, the report of an episode
    being watched again would take its watched mark away after it ended."""
    from kofin.sync.backends.api import library

    w, server, playing, clock = _played_here(store, monkeypatch, [movie()])
    playing[0] = {"Id": "a"}
    w.command("userdata", [{"ItemId": "a", "Played": False, "PlayCount": 2}])
    playing[0] = None
    # The stop's own entry is lost; the server has it all the same.
    server.libraries[LIB][0]["UserData"] = {"Played": True, "PlayCount": 2}
    w.release_userdata()
    clock[0] += library.HELD_USERDATA_GRACE - 1
    w.release_userdata()
    assert _user_data(store, "a") == {} and list(w._held_userdata) == ["a"]
    clock[0] += 2
    w.release_userdata()
    assert _user_data(store, "a")["Played"] and w._held_userdata == {}
    assert _user_data(store, "a")["PlayCount"] == 2

    # Played again before the grace was over: held for the new playback.
    w.command("userdata", [{"ItemId": "a", "Played": True, "PlayCount": 3}])
    playing[0] = {"Id": "a"}
    w.command("userdata", [{"ItemId": "a", "Played": True, "PlayCount": 4}])
    playing[0] = None
    w.release_userdata()
    playing[0] = {"Id": "a"}
    clock[0] += library.HELD_USERDATA_GRACE + 5
    w.release_userdata()
    assert _user_data(store, "a")["PlayCount"] == 3


def test_a_release_the_server_cannot_answer_is_asked_again(store, monkeypatch):
    from kofin.sync.backends.api import library

    w, server, playing, clock = _played_here(store, monkeypatch, [movie()])
    playing[0] = {"Id": "a"}
    w.command("userdata", [{"ItemId": "a", "Played": True, "PlayCount": 1}])
    playing[0] = None
    server.libraries[LIB][0]["UserData"] = {"Played": True, "PlayCount": 1}
    answer = server.items

    def away(params, paced=False):
        raise OSError("server away")

    server.items = away
    w.release_userdata()
    clock[0] += library.HELD_USERDATA_GRACE + 1
    w.release_userdata()
    # Not a failure of the tick, and nothing lost: asked again a grace on.
    assert list(w._held_userdata) == ["a"] and _user_data(store, "a") == {}
    server.items = answer
    w.release_userdata()
    assert list(w._held_userdata) == ["a"]
    clock[0] += library.HELD_USERDATA_GRACE + 1
    w.release_userdata()
    assert _user_data(store, "a")["Played"] and w._held_userdata == {}


def test_a_release_whose_publish_failed_is_still_held(store, monkeypatch):
    """A release has no queue behind it, so what it holds is dropped only
    once its publish has succeeded."""
    from kofin.sync.backends.api import library

    w, server, playing, clock = _played_here(store, monkeypatch, [movie()])
    playing[0] = {"Id": "a"}
    w.command("userdata", [{"ItemId": "a", "Played": True, "PlayCount": 1}])
    playing[0] = None
    server.libraries[LIB][0]["UserData"] = {"Played": True, "PlayCount": 1}
    w.release_userdata()
    clock[0] += library.HELD_USERDATA_GRACE + 1
    publish = store.publish

    def locked(*args, **kwargs):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(store, "publish", locked)
    with pytest.raises(RuntimeError):
        w.release_userdata()
    assert list(w._held_userdata) == ["a"]
    monkeypatch.setattr(store, "publish", publish)
    w.release_userdata()
    assert _user_data(store, "a")["Played"] and w._held_userdata == {}


def test_a_full_item_arriving_mid_play_does_not_carry_its_user_data(store, monkeypatch):
    """A listing, a catch-up or a metadata change during a play carries the
    server's count for the play in progress as surely as a user data event
    does."""
    w, server, playing, clock = _played_here(store, monkeypatch, [movie(), movie("b")])
    playing[0] = {"Id": "a"}
    for row in server.libraries[LIB]:
        row["UserData"] = {"Played": True, "PlayCount": 1}
        row["Overview"] = "Edited"

    w.command("changed", ["a", "b"])
    # The metadata is taken; the user data of what is playing waits.
    assert store.item("a")["Overview"] == store.item("b")["Overview"] == "Edited"
    assert _user_data(store, "a") == {} and _user_data(store, "b")["Played"]
    assert w._held_userdata["a"][0]["PlayCount"] == 1

    # A complete listing during the play is no different.
    w._held_userdata.clear()
    w.full_sync()
    assert _user_data(store, "a") == {} and list(w._held_userdata) == ["a"]


def test_a_watched_mark_goes_to_the_server_without_a_count(store, monkeypatch):
    """Kodi counts its own plays and the server the ones it is told of, so a
    count sent with the mark would replace the server's."""
    server = Server({LIB: [movie()]})
    store.publish([movie()], library=LIB)
    w = worker(store, server, [LIB], monkeypatch)
    store.local("a", {"playcount": 4})
    w.flush_local()
    assert server.updated == [("a", {"Played": True})]
    store.local("a", {"playcount": 0, "position": 30.0})
    w.flush_local()
    assert server.updated[-1] == (
        "a",
        {"Played": False, "PlaybackPositionTicks": 300000000},
    )
    assert store.local_pending() == []


def _refusing(server, monkeypatch, item_id, status):
    from kofin.core.http import HttpError

    update = server.update_user_data

    def refuse(target, payload):
        if target == item_id:
            raise HttpError(
                status, "POST /UserItems/%s/UserData -> %d" % (target, status)
            )
        update(target, payload)

    monkeypatch.setattr(server, "update_user_data", refuse)


def test_an_edit_of_an_item_the_server_deleted_is_dropped_and_the_rest_go(
    store, monkeypatch
):
    """An edit of an item the server deleted would fail on every tick; it is
    dropped, and the edits behind it still go."""
    server = Server({LIB: [movie(), movie("b")]})
    store.publish([movie(), movie("b")], library=LIB)
    w = worker(store, server, [LIB], monkeypatch)
    store.local("gone", {"playcount": 1, "position": 0.0})
    store.local("a", {"playcount": 2})
    store.local("b", {"playcount": 0})
    _refusing(server, monkeypatch, "gone", 404)

    w.flush_local()
    assert sorted(server.updated) == [("a", {"Played": True}), ("b", {"Played": False})]
    assert store.local_pending() == []


def test_an_item_deleted_between_the_edit_and_its_reading_back_is_dropped_too(
    store, monkeypatch
):
    from kofin.core.http import HttpError

    server = Server({LIB: [movie()]})
    store.publish([movie()], library=LIB)
    w = worker(store, server, [LIB], monkeypatch)
    store.local("a", {"playcount": 1})

    def gone(item_id):
        raise HttpError(404, "GET /Items/%s -> 404" % item_id)

    monkeypatch.setattr(server, "item", gone)
    w.flush_local()
    assert server.updated == [("a", {"Played": True})]
    assert store.local_pending() == []


def test_an_edit_the_server_refuses_stays_and_does_not_hold_the_others_back(
    store, monkeypatch
):
    from kofin.core.http import HttpError

    server = Server({LIB: [movie(), movie("b")]})
    store.publish([movie(), movie("b")], library=LIB)
    w = worker(store, server, [LIB], monkeypatch)
    store.local("a", {"playcount": 2})
    store.local("b", {"playcount": 1})
    _refusing(server, monkeypatch, "a", 500)

    with pytest.raises(HttpError):
        w.flush_local()
    assert server.updated == [("b", {"Played": True})]
    assert store.local_pending() == [("a", {"playcount": 2})]


@pytest.mark.parametrize("refusal", ["unreachable", "unauthorized"])
def test_a_server_out_of_reach_ends_the_outbox_round_at_its_first_edit(
    store, monkeypatch, refusal
):
    """Every edit behind the first would fail alike, each after a connect
    timeout of its own: they wait for the next round."""
    from kofin.core.http import ServerUnreachable, Unauthorized

    failure = {
        "unreachable": ServerUnreachable("POST /UserItems/a/UserData: timed out"),
        "unauthorized": Unauthorized("POST /UserItems/a/UserData -> 401"),
    }[refusal]
    server = Server({LIB: [movie(), movie("b")]})
    store.publish([movie(), movie("b")], library=LIB)
    w = worker(store, server, [LIB], monkeypatch)
    store.local("a", {"playcount": 1})
    store.local("b", {"playcount": 0})
    sent = []

    def refuse(item_id, payload):
        sent.append(item_id)
        raise failure

    monkeypatch.setattr(server, "update_user_data", refuse)
    with pytest.raises(type(failure)):
        w.flush_local()
    assert len(sent) == 1
    assert sorted(store.local_pending()) == [
        ("a", {"playcount": 1}),
        ("b", {"playcount": 0}),
    ]


def test_an_item_whose_reading_back_times_out_does_not_hold_the_others_back(
    store, monkeypatch
):
    """The write went through, so the server is there: the failure is the
    item's, and the edits behind it still go."""
    from kofin.core.http import ServerUnreachable

    server = Server({LIB: [movie(), movie("b")]})
    store.publish([movie(), movie("b")], library=LIB)
    w = worker(store, server, [LIB], monkeypatch)
    store.local("a", {"playcount": 1})
    store.local("b", {"playcount": 1})
    item = server.item

    def hangs(item_id):
        if item_id == "a":
            raise ServerUnreachable("GET /Items/a: read timed out")
        return item(item_id)

    monkeypatch.setattr(server, "item", hangs)
    with pytest.raises(ServerUnreachable):
        w.flush_local()
    assert sorted(server.updated) == [("a", {"Played": True}), ("b", {"Played": True})]
    assert store.local_pending() == [("a", {"playcount": 1})]


def _stopping(w):
    """The stop flag, raised by appending to the list returned."""
    raised: list = []
    w._stop_event = SimpleNamespace(is_set=lambda: bool(raised), wait=lambda s: False)
    return raised


def test_a_stop_ends_the_outbox_round_between_edits(store, monkeypatch):
    server = Server({LIB: [movie(), movie("b")]})
    store.publish([movie(), movie("b")], library=LIB)
    w = worker(store, server, [LIB], monkeypatch)
    store.local("a", {"playcount": 1})
    store.local("b", {"playcount": 1})
    stop = _stopping(w)
    update = server.update_user_data

    def update_then_stop(item_id, payload):
        update(item_id, payload)
        stop.append(True)

    monkeypatch.setattr(server, "update_user_data", update_then_stop)
    with pytest.raises(InterruptedError):
        w.flush_local()
    assert len(server.updated) == 1 and len(store.local_pending()) == 1


def test_a_stop_ends_a_large_fetch_between_its_requests(store, monkeypatch):
    """Fifty items a request, and one more for each movie with extras."""
    ids = ["m%03d" % n for n in range(120)]
    server = Server({LIB: [movie(i, SpecialFeatureCount=1) for i in ids]})
    w = worker(store, server, [LIB], monkeypatch)
    stop = _stopping(w)
    asked = []
    items = server.items

    def listing(params, paced=False):
        asked.append("items")
        return items(params)

    def features(item_id):
        asked.append(item_id)
        stop.append(True)
        return []

    server.items = listing
    server.special_features = features
    with pytest.raises(InterruptedError):
        w.fetch_items(ids)
    assert asked == ["items", "items", "items", "m000"]

    stop.clear()
    asked.clear()
    server.special_features = lambda item_id: []

    def listing_then_stop(params, paced=False):
        stop.append(True)
        return listing(params)

    server.items = listing_then_stop
    with pytest.raises(InterruptedError):
        w.fetch_items(ids)
    assert asked == ["items"]


def test_a_stop_ends_the_placement_of_new_items_between_its_requests(
    store, monkeypatch
):
    """A record that names no library has its item's ancestors asked for."""
    from kofin.sync.changefeed import ChangeRecord, unix_to_watermark

    ids = ["n%03d" % n for n in range(5)]
    server = Server({LIB: [movie(i) for i in ids]})
    store.set_watermark(watermark=unix_to_watermark(500), enumerated=time.time())
    feed = Feed([ChangeRecord(i, "Added") for i in ids], server_time=900)
    w = worker(store, server, [LIB], monkeypatch, feed=feed)
    stop = _stopping(w)
    asked = []
    ancestors = server.ancestors

    def ancestors_then_stop(item_id):
        asked.append(item_id)
        stop.append(True)
        return ancestors(item_id)

    server.ancestors = ancestors_then_stop
    with pytest.raises(InterruptedError):
        w.catch_up()
    assert asked == ["n000"]
    assert store.watermark()[0] == unix_to_watermark(500)


def _artist_with_albums(server, store):
    """An artist's folder with two albums of two songs each, published and
    on the server; the albums' parent is the artist's folder."""
    from tests.unit.apifixtures import ALBUM, ALBUM2, ARTIST, album_bundle

    items = album_bundle(ALBUM, ARTIST, 2, "t", ParentId=ARTIST)
    items += album_bundle(ALBUM2, ARTIST, 2, "u", ParentId=ARTIST)[1:]
    store.publish(items, library=LIB)
    server.libraries[LIB] = [dict(i) for i in items]
    return items


def _removed(store, items):
    return {
        i["Id"]
        for i in items
        if (state := store.state(i["Id"])) is not None and state.operation == "remove"
    }


def test_an_artist_removed_takes_the_albums_the_server_no_longer_lists(
    store, monkeypatch
):
    """Deleting an artist's folder, Jellyfin announces the artist alone: its
    songs are gone and each album still answers by id, in no listing. The
    removal asks for the albums and songs inside the library and removes
    what is not there."""
    from tests.unit.apifixtures import ALBUM, ALBUM2, ARTIST

    server = Server({LIB: []})
    items = _artist_with_albums(server, store)
    w = worker(store, server, [LIB], monkeypatch)
    # The artist and the first album's folder are gone; the second album
    # was moved out of the folder first, and is still listed.
    server.libraries[LIB] = [
        i for i in items if i["Id"] == ALBUM2 or i.get("AlbumId") == ALBUM2
    ]
    w.command("removed", [ARTIST])
    assert _removed(store, items) == {ARTIST, ALBUM, "tc31", "tc32"}
    assert store.state(ALBUM2).operation == "upsert"


def test_a_catch_up_removes_a_removed_artists_unlisted_albums(store, monkeypatch):
    from kofin.sync.changefeed import ChangeRecord, unix_to_watermark
    from tests.unit.apifixtures import ALBUM, ALBUM2, ARTIST

    server = Server({LIB: []})
    items = _artist_with_albums(server, store)
    store.set_watermark(watermark=unix_to_watermark(500), enumerated=time.time())
    server.libraries[LIB] = []
    feed = Feed([ChangeRecord(ARTIST, "Removed")], server_time=1200)
    w = worker(store, server, [LIB], monkeypatch, feed=feed)
    w.catch_up()
    assert _removed(store, items) == {
        ARTIST,
        ALBUM,
        ALBUM2,
        "tc31",
        "tc32",
        "ud41",
        "ud42",
    }


def test_an_album_the_removal_names_with_its_artist_takes_its_songs(store, monkeypatch):
    """An album's removal does not take its songs, so an album the batch
    already names with its artist has its songs asked for as well."""
    from kofin.sync.changefeed import ChangeRecord, unix_to_watermark
    from tests.unit.apifixtures import ALBUM, ALBUM2, ARTIST

    server = Server({LIB: []})
    items = _artist_with_albums(server, store)
    store.set_watermark(watermark=unix_to_watermark(500), enumerated=time.time())
    server.libraries[LIB] = []
    feed = Feed(
        [ChangeRecord(ARTIST, "Removed"), ChangeRecord(ALBUM, "Removed")],
        server_time=1200,
    )
    w = worker(store, server, [LIB], monkeypatch, feed=feed)
    w.catch_up()
    assert _removed(store, items) == {
        ARTIST,
        ALBUM,
        ALBUM2,
        "tc31",
        "tc32",
        "ud41",
        "ud42",
    }


def test_a_removal_of_no_artist_asks_the_server_nothing(store, monkeypatch):
    server = Server({LIB: [movie(), movie("b")]})
    store.publish([movie(), movie("b")], library=LIB)
    asked = []
    original = server.items
    server.items = lambda params, paced=False: asked.append(params) or original(params)
    w = worker(store, server, [LIB], monkeypatch)
    w.command("removed", ["a"])
    assert store.state("a").operation == "remove"
    assert asked == []


def _music_views(*libraries):
    return [
        {"Id": lib, "CollectionType": "music", "Name": "Tunes " + lib[:1]}
        for lib in libraries
    ]


def test_a_new_artist_is_placed_in_the_library_that_credits_it(store, monkeypatch):
    """Jellyfin makes an artist from its songs' tags, often after the album
    has been filed, and the feed names no library for it. Its ancestors are
    none, and a listing by id answers it under every library."""
    from kofin.sync.changefeed import ChangeRecord, unix_to_watermark
    from tests.unit.apifixtures import ALBUM, ALBUM2, ARTIST, ARTIST2, album_bundle

    theirs = album_bundle(ALBUM, ARTIST2, 1, "t")
    ours = album_bundle(ALBUM2, ARTIST, 2, "u")
    store.publish(theirs, library=LIB)
    store.publish(ours[1:], library=LIB2)
    store.set_watermark(watermark=unix_to_watermark(500), enumerated=time.time())
    server = Server({LIB: theirs, LIB2: ours}, views=_music_views(LIB, LIB2))
    w = worker(
        store,
        server,
        [LIB, LIB2],
        monkeypatch,
        feed=Feed([ChangeRecord(ARTIST, "Added")], server_time=1200),
    )
    w.catch_up()
    assert store.records(pinned=False)[ARTIST].library == LIB2


def test_an_artist_no_selected_music_library_credits_is_not_placed(store, monkeypatch):
    from kofin.sync.changefeed import ChangeRecord, unix_to_watermark
    from tests.unit.apifixtures import ALBUM, ALBUM2, ARTIST, ARTIST2, album_bundle

    lib3 = "3" * 32
    server = Server(
        {
            LIB: [movie()],
            LIB2: album_bundle(ALBUM, ARTIST2, 1, "t"),
            lib3: album_bundle(ALBUM2, ARTIST, 1, "u"),
        },
        views=[{"Id": LIB, "CollectionType": "movies", "Name": "Films"}]
        + _music_views(LIB2, lib3),
    )
    store.set_watermark(watermark=unix_to_watermark(500), enumerated=time.time())
    asked = []
    items = server.items
    server.items = lambda params, paced=False: (
        asked.append(params["ParentId"]) if params.get("ArtistIds") else None
    ) or items(params)
    w = worker(
        store,
        server,
        [LIB, LIB2],
        monkeypatch,
        feed=Feed([ChangeRecord(ARTIST, "Added")], server_time=1200),
    )
    w.catch_up()
    assert ARTIST not in store.records(pinned=False)
    assert asked == [LIB2]


def _asked(server):
    """Record the ids each request names."""
    asked = []
    items = server.items

    def recording(params, paced=False):
        if params.get("Ids"):
            asked.extend(params["Ids"].split(","))
        return items(params)

    server.items = recording
    return asked


def test_a_refresh_asks_for_a_show_with_its_seasons_and_episodes(store, monkeypatch):
    """Kodi names the show alone, whatever the viewer answered about its
    episodes, and a server that corrected an answer without announcing it
    sends no event for any of them."""
    from tests.unit.apifixtures import SHOW2

    store.publish(show_bundle(episodes=2) + show_bundle(SHOW2, 1), library=LIB2)
    fresh = show_bundle(episodes=2)
    fresh[-1]["UserData"] = {"Played": True, "PlayCount": 2}
    server = Server({LIB2: fresh + show_bundle(SHOW2, 1)})
    asked = _asked(server)
    w = worker(store, server, [LIB2], monkeypatch)
    w._catchup_due = 10**9

    w.command("RefreshItems", {"Id": SHOW})

    assert sorted(asked) == sorted(i["Id"] for i in fresh)
    assert store.records(pinned=False)["ea12"].item["UserData"]["PlayCount"] == 2
    # Nothing is left to the catch-up, and the answer is whole as of one
    # moment: the pass does not wait for an echo of it.
    assert w._catchup_due == 10**9
    assert w._bar().attended
    assert not _settling(w, monkeypatch)


def test_a_refresh_asks_for_an_album_or_an_artist_with_its_songs(store, monkeypatch):
    """An album is its songs; an artist is the albums that credit it, their
    songs and its songs without an album. Another artist's are not asked
    for."""
    from tests.unit.apifixtures import ALBUM, ALBUM2, ARTIST, ARTIST2, album_bundle
    from tests.unit.apifixtures import song

    other = "a7" * 16
    items = album_bundle(ALBUM, ARTIST, 2, "t")
    items += album_bundle(ALBUM2, ARTIST, 2, "u")[1:]
    items += [song("single", None, 1, ARTIST)]
    items += album_bundle(other, ARTIST2, 1, "v")
    store.publish(items, library=LIB)
    server = Server(
        {LIB: [dict(i) for i in items]},
        views=[{"Id": LIB, "CollectionType": "music", "Name": "Tunes"}],
    )
    for item in server.libraries[LIB]:
        if item["Id"] == "tc32":
            item["UserData"] = {"Played": True, "PlayCount": 5}
    asked = _asked(server)
    w = worker(store, server, [LIB], monkeypatch)

    w.command("RefreshItems", {"Id": ALBUM})
    assert sorted(asked) == sorted([ALBUM, "tc31", "tc32"])
    assert store.records(pinned=False)["tc32"].item["UserData"]["PlayCount"] == 5

    del asked[:]
    w.command("RefreshItems", {"Id": ARTIST})
    assert sorted(asked) == sorted(
        [ARTIST, ALBUM, ALBUM2, "tc31", "tc32", "ud41", "ud42", "single"]
    )


def test_a_refresh_asks_by_id_for_an_item_the_catalogue_lacks(store, monkeypatch):
    """A change the websocket names leaves such an item to the catch-up. A
    catch-up cannot see what a refresh is for, a server that corrected an
    answer and announced nothing, so what the viewer named is asked for."""
    store.publish([movie()], library=LIB)
    server = Server({LIB: [movie(), movie("b")]})
    asked = _asked(server)
    w = worker(store, server, [LIB], monkeypatch)
    w._catchup_due = 10**9

    w.command("RefreshItems", {"Id": "b"})
    assert asked == ["b"]
    assert "b" in store.records(pinned=False)
    assert w._catchup_due == 10**9

    # One the server does not list either is nothing to publish.
    before = store.generation()
    w.command("RefreshItems", {"Id": "nowhere"})
    assert store.generation() == before
    assert w._catchup_due == 10**9

    # The websocket's own rule is where it was.
    w.command("changed", ["c"])
    assert w._catchup_due == 0

    w.enqueue_command("RefreshItems", {"Id": "a"})
    assert w._queue.get_nowait() == ("RefreshItems", {"Id": "a"})


def test_the_library_thread_starts_with_no_refresh_named(store, monkeypatch):
    """The pass takes the name down as its refresh ends, unless the thread
    died inside it. Left up, the provider takes a viewer's Refresh of that
    one item for the pass's and tells nobody."""
    from kofin.core import state
    from tests.unit.fakes import FakeWindow

    FakeWindow.store = {}
    monkeypatch.setattr("xbmcgui.Window", FakeWindow)
    state.set_native_refresh("left-by-a-thread-that-died")
    w = worker(store, Server({LIB: []}), [LIB], monkeypatch)
    seen = []
    monkeypatch.setattr(w, "_run", lambda monitor: seen.append(state.native_refresh()))
    w._bar = lambda: SimpleNamespace(finish=lambda: None)
    w.run()
    assert seen == [""]
