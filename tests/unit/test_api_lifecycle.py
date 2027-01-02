"""Native lifecycle through the fake Kodi: import, patch, refresh, remove."""

import copy

import pytest

from kofin.sync import private
from kofin.sync.backends.api import capabilities, metadata, native, patch, paths
from kofin.sync.backends.api.native import Native
from kofin.sync.backends.api.store import Store, namespace
from kofin.sync.catalogue import BackendMismatch, EarlierLibrary
from tests.unit.apifixtures import (  # noqa: F401
    LIB,
    LIB2,
    SHOW,
    SHOW2,
    backend,
    album_bundle,
    boxset,
    episode,
    kodi,
    methods,
    movie,
    musicvideo,
    season,
    series,
    show_bundle,
    store,
)


def test_complete_movie_lifecycle_and_foreign_item_survives(store, backend, kodi):
    backend.setup()
    store.publish([movie()], library=LIB)
    backend.reconcile()
    first = store.mapping("a").kodi_id
    assert store.state("a").applied == 1
    # A first import scans the root, which lists every movie as a file under
    # its own folder's URL; the folder is then bound, noupdate, so the info
    # dialog finds a scraper on it and Update library skips it.
    assert kodi.bindings == {
        paths.library_dir(store.namespace, LIB, "movies"): "movies",
        paths.movie_dir(store.namespace, LIB, "a"): "movies",
    }
    assert kodi.noupdate[paths.movie_dir(store.namespace, LIB, "a")] is True
    assert kodi.scanned == [paths.library_dir(store.namespace, LIB, "movies")]
    assert kodi.rows["Movie"][first]["file"].startswith(
        paths.movie_dir(store.namespace, LIB, "a")
    )
    # A scanner row built from the same policy needs no patch at all.
    assert not methods(kodi, "VideoLibrary.SetMovieDetails")
    store.publish(
        [
            movie(
                Overview="Changed",
                People=[{"Name": "New actor", "Type": "Actor"}],
                UserData={
                    "Played": True,
                    "PlayCount": 4,
                    "PlaybackPositionTicks": 300000000,
                },
            )
        ],
        library=LIB,
    )
    backend.reconcile()
    second = store.mapping("a").kodi_id
    assert second != first
    assert kodi.rows["Movie"][second]["playcount"] == 4
    assert kodi.rows["Movie"][second]["resume"]["position"] == 30
    kodi.rows["Movie"][900] = {
        "movieid": 900,
        "file": "/foreign/movie.mkv",
        "uniqueid": {"imdb": "foreign"},
    }
    store.publish([], library=LIB)
    backend.reconcile()
    assert set(kodi.rows["Movie"]) == {900}
    assert not store.pending()
    assert kodi.bindings == {}


def test_show_import_files_seasons_and_episodes_under_the_show(store, backend, kodi):
    items = show_bundle(seasons=(1, 2)) + [
        season(SHOW[:4] + "s0", SHOW, 0, Name="Specials")
    ]
    items[1]["Name"] = "Book One"
    store.publish(items, library=LIB)
    backend.reconcile()
    assert not store.pending()
    assert kodi.bindings == {
        paths.library_dir(store.namespace, LIB, "tvshows"): "tvshows",
        paths.show_dir(store.namespace, LIB, SHOW): "tvshows",
    }
    # Kodi finds a plugin folder's scraper only through the folder's own
    # binding, so every show is bound before the root is scanned.
    assert [p for m, p in kodi.calls if m == "VideoLibrary.SetSourceContent"][1] == {
        "path": paths.show_dir(store.namespace, LIB, SHOW),
        "content": "tvshows",
        "scraperid": "metadata.local",
        "containssingleitem": True,
        "usedirectorynames": False,
        "noupdate": False,
        "refresh": False,
    }
    assert kodi.scanned == [paths.library_dir(store.namespace, LIB, "tvshows")]
    show = kodi.owned("Series")[SHOW]
    assert show["file"] == paths.show_dir(store.namespace, LIB, SHOW)
    assert "Favorite tvshows" in show["tag"]
    episodes = kodi.owned("Episode")
    assert len(episodes) == 2
    assert all(r["tvshowid"] == show["tvshowid"] for r in episodes.values())
    assert episodes["ea11"]["file"] == paths.playback_url(
        store.namespace, "Episode", LIB, "ea11", SHOW
    )
    seasons = {r["season"]: r for r in kodi.rows["Season"].values()}
    assert seasons[1]["title"] == "Book One"
    assert seasons[2]["title"] == "Season 2"
    assert store.mapping(SHOW[:4] + "s1").kodi_id == seasons[1]["seasonid"]
    # An empty specials season is invisible to GetSeasons: applied, no row.
    assert store.mapping(SHOW[:4] + "s0").kodi_id is None
    # addSeason named it at import; the defaults are Kodi's own labels.
    assert not methods(kodi, "VideoLibrary.SetSeasonDetails")
    assert not methods(kodi, "VideoLibrary.SetEpisodeDetails")
    store.publish([season(SHOW[:4] + "s1", SHOW, 1, Name="Book Uno")])
    backend.reconcile()
    assert [p["title"] for p in methods(kodi, "VideoLibrary.SetSeasonDetails")] == [
        "Book Uno"
    ]
    assert seasons[1]["title"] == "Book Uno"
    store.publish([season(SHOW[:4] + "s1", SHOW, 1)])
    backend.reconcile()
    # Withdrawn custom name: cleared once, then left to Kodi's label.
    assert [p["title"] for p in methods(kodi, "VideoLibrary.SetSeasonDetails")] == [
        "Book Uno",
        "",
    ]
    assert seasons[1]["title"] == "Season 1"
    assert not store.pending()


def test_a_new_episode_of_a_filed_show_is_scanned_by_the_show_s_folder(
    store, backend, kodi
):
    """The root's listing names every show of the library, built from the
    catalogue. A show Kodi already lists under our folder is found by its
    folder's path, so its new episode is filed by a scan of that folder,
    and the folders of two such shows are one scan."""
    store.publish(show_bundle() + show_bundle(SHOW2), library=LIB)
    backend.reconcile()
    root = paths.library_dir(store.namespace, LIB, "tvshows")
    assert kodi.scanned == [root]

    kodi.scanned.clear()
    store.publish(
        [episode("ea13", number=3), episode("eb23", SHOW2, number=3)],
        membership=LIB,
    )
    backend.reconcile()

    assert kodi.scanned == [
        paths.multipath(
            [
                paths.show_dir(store.namespace, LIB, SHOW),
                paths.show_dir(store.namespace, LIB, SHOW2),
            ]
        )
    ]
    assert {"ea13", "eb23"} <= set(kodi.owned("Episode"))
    assert not store.pending()


def test_a_new_show_is_scanned_from_the_root(store, backend, kodi):
    """Kodi makes the item of a folder it is asked for itself, without the
    tag the root's listing gives a show: a show with no row needs the root,
    and so does every other show's episode in the same pass."""
    store.publish(show_bundle(), library=LIB)
    backend.reconcile()
    kodi.scanned.clear()

    store.publish([episode("ea13", number=3)] + show_bundle(SHOW2), membership=LIB)
    backend.reconcile()

    assert kodi.scanned == [paths.library_dir(store.namespace, LIB, "tvshows")]
    assert {"ea13", "eb21", "eb22"} <= set(kodi.owned("Episode"))
    assert not store.pending()


def test_new_episodes_of_many_shows_are_scanned_from_the_root(
    store, backend, kodi, monkeypatch
):
    monkeypatch.setattr(native, "SHOW_FOLDER_SCANS", 1)
    store.publish(show_bundle() + show_bundle(SHOW2), library=LIB)
    backend.reconcile()
    kodi.scanned.clear()

    store.publish(
        [episode("ea13", number=3), episode("eb23", SHOW2, number=3)],
        membership=LIB,
    )
    backend.reconcile()

    assert kodi.scanned == [paths.library_dir(store.namespace, LIB, "tvshows")]
    assert not store.pending()


def test_an_episode_a_show_folder_scan_did_not_file_is_scanned_from_the_root(
    store, backend, kodi, monkeypatch
):
    """Kodi skips a folder whose listing matches the hash it stored for it,
    and a folder scan hashes the folder differently from the root's
    listing: an episode a folder scan left unfiled is the root's next."""
    store.publish(show_bundle(), library=LIB)
    backend.reconcile()
    kodi.scanned.clear()
    scan = kodi.scan

    def skipping(directory):
        location = paths.parse(directory)
        if location is not None and location.series:
            kodi.scanned.append(directory)
            kodi.monitor.finished += 1
            return
        scan(directory)

    monkeypatch.setattr(kodi, "scan", skipping)
    store.publish([episode("ea13", number=3)], membership=LIB)
    with pytest.raises(RuntimeError):
        backend.reconcile()
    assert kodi.scanned == [paths.show_dir(store.namespace, LIB, SHOW)]
    assert store.pending()

    kodi.scanned.clear()
    backend.reconcile()

    assert kodi.scanned == [paths.library_dir(store.namespace, LIB, "tvshows")]
    assert "ea13" in kodi.owned("Episode")
    assert not store.pending()


def test_an_episode_filed_by_its_show_s_folder_is_scanned_there_again(
    store, backend, kodi
):
    """Only a pass that did not complete sends the episodes it left to a
    folder scan to the root: Kodi removing the row again is a new episode
    like any other."""
    store.publish(show_bundle(), library=LIB)
    backend.reconcile()
    folder = paths.show_dir(store.namespace, LIB, SHOW)
    for _ in range(2):
        kodi.scanned.clear()
        row = kodi.owned("Episode")["ea12"]
        del kodi.rows["Episode"][row["episodeid"]]
        store.invalidate(["ea12"])
        backend.reconcile()
        assert kodi.scanned == [folder]
        assert "ea12" in kodi.owned("Episode")


def test_episode_refresh_changes_id_and_restores_userdata(store, backend, kodi):
    store.publish(show_bundle(), library=LIB)
    backend.reconcile()
    old = store.mapping("ea11").kodi_id
    kodi.rows["Episode"][old]["playcount"] = 3
    store.publish([episode("ea11", People=[{"Name": "Other", "Type": "GuestStar"}])])
    backend.reconcile()
    # A real local edit beats the refresh: delivered first, never overwritten.
    assert store.local_pending() == [("ea11", {"playcount": 3})]
    # Delivered to the server and re-fetched, as flush_local does.
    store.local_done("ea11", {"playcount": 3})
    store.publish(
        [
            episode(
                "ea11",
                People=[{"Name": "Other", "Type": "GuestStar"}],
                UserData={"Played": True, "PlayCount": 3},
            )
        ]
    )
    backend.reconcile()
    new = store.mapping("ea11").kodi_id
    assert kodi.rows["Episode"][new]["playcount"] == 3
    assert new != old
    assert methods(kodi, "VideoLibrary.RefreshEpisode") == [
        {"episodeid": old, "ignorenfo": False}
    ]
    assert kodi.rows["Episode"][new]["uniqueid"][
        "kofinrefresh"
    ] == metadata.refresh_token(store.item("ea11"))
    assert not store.pending()


def test_a_show_cast_change_refreshes_the_show_alone(store, backend, kodi, monkeypatch):
    """Asked to refresh the episodes as well, Kodi deletes the show and
    every episode and imports them again under new ids, and a play count
    set in Kodi is lost."""
    store.publish(show_bundle(episodes=3), library=LIB)
    backend.reconcile()
    show = store.mapping(SHOW).kodi_id
    episodes = {i: store.mapping(i).kodi_id for i in ("ea11", "ea12", "ea13")}
    seasons = dict(kodi.rows["Season"])
    kodi.rows["Episode"][episodes["ea12"]]["playcount"] = 1
    store.publish([series(People=[{"Name": "Recast", "Type": "Actor"}])])
    kodi.calls.clear()
    lines = []
    monkeypatch.setattr(patch.LOG, "debug", lambda msg, *a: lines.append(msg % a))
    backend.reconcile()
    assert methods(kodi, "VideoLibrary.RefreshTVShow") == [
        {"tvshowid": show, "ignorenfo": False, "refreshepisodes": False}
    ]
    assert store.mapping(SHOW).kodi_id == show
    assert kodi.rows["Series"][show]["uniqueid"][
        "kofinrefresh"
    ] == metadata.refresh_token(
        store.item(SHOW),
        [r.item for r in store.records(kind="Season", parent_id=SHOW).values()],
    )
    # No episode and no season was touched: the same rows, and the watched
    # mark a viewer set in Kodi is where it was.
    assert {i: store.mapping(i).kodi_id for i in episodes} == episodes
    assert kodi.rows["Episode"][episodes["ea12"]]["playcount"] == 1
    assert kodi.rows["Season"] == seasons
    assert not methods(kodi, "VideoLibrary.RefreshEpisode")
    assert not store.pending()
    # And the log says why the show was refreshed.
    assert "refreshing series %s: its cast moved" % SHOW in lines


def test_removing_one_of_two_libraries_clears_only_that_one_in_one_call(
    store, backend, kodi
):
    membership = {}
    items = []
    for library, show_id in ((LIB, SHOW), (LIB2, SHOW2)):
        for item in show_bundle(show_id) + [movie("m" + library[0])]:
            items.append(item)
            membership[item["Id"]] = library
    store.publish(items, membership=membership, complete_libraries=[LIB, LIB2])
    backend.reconcile()
    assert len(kodi.owned("Series")) == 2 and len(kodi.owned("Movie")) == 2
    kodi.calls.clear()
    kodi.builtins.clear()
    store.publish([], library=LIB)
    backend.reconcile()
    clears = methods(kodi, "VideoLibrary.SetSourceContent")
    assert clears == [
        {
            "path": paths.library_root(store.namespace, LIB),
            "content": "none",
            "clearmode": "remove",
            "refresh": False,
        }
    ]
    assert not methods(kodi, "VideoLibrary.RemoveTVShow")
    assert not methods(kodi, "VideoLibrary.RemoveMovie")
    assert set(kodi.owned("Series")) == {SHOW2}
    assert set(kodi.owned("Movie")) == {"m2"}
    # The home widgets hear of it through a scan of a directory that is not
    # there. No scan with no directory, which walks every bound folder of
    # the libraries that stay, and no clean, which asks the add-on about
    # every one of them and deletes the row of any it gets no answer for.
    assert kodi.builtins == []
    assert not methods(kodi, "VideoLibrary.Clean")
    assert [p["directory"] for p in methods(kodi, "VideoLibrary.Scan")] == [
        native.NOWHERE
    ]
    assert not store.pending()
    assert set(kodi.bindings) == {
        paths.library_dir(store.namespace, LIB2, "tvshows"),
        paths.show_dir(store.namespace, LIB2, SHOW2),
        paths.library_dir(store.namespace, LIB2, "movies"),
        paths.movie_dir(store.namespace, LIB2, "m2"),
    }
    assert set(store.bindings()) == set(kodi.bindings)
    # The survivor was re-read, not re-imported.
    assert store.mapping(SHOW2).kodi_id in kodi.rows["Series"]


def test_a_library_without_movies_leaves_with_an_event_and_no_walk(
    store, backend, kodi
):
    membership = {}
    items = []
    for library, show_id in ((LIB, SHOW), (LIB2, SHOW2)):
        for item in show_bundle(show_id):
            items.append(item)
            membership[item["Id"]] = library
    store.publish(items, membership=membership, complete_libraries=[LIB, LIB2])
    backend.reconcile()
    kodi.calls.clear()
    kodi.builtins.clear()
    kodi.scanned.clear()
    store.publish([], library=LIB)
    backend.reconcile()
    assert set(kodi.owned("Series")) == {SHOW2}
    assert kodi.builtins == []
    assert not methods(kodi, "VideoLibrary.Clean")
    # The one scan is of a directory that is not there.
    assert kodi.scanned == [native.NOWHERE]
    assert not store.pending()


def test_a_show_library_leaving_rereads_only_the_shows_kodi_could_have_merged(
    store, backend, kodi
):
    """Kodi files a show onto an existing row of the same title and
    premiere, or the same default id, whatever library it came from, so
    such a copy may have gone with the library."""
    third = "c" * 32
    membership = {}
    items = []
    bundles = (
        (LIB, show_bundle(SHOW)),
        (LIB2, show_bundle(SHOW2)),
        (third, show_bundle("d" * 32)),
    )
    for number, (library, bundle) in enumerate(bundles):
        for item in bundle:
            if item["Type"] == "Series":
                # The first two are one show to Kodi; the third is its own.
                item["Name"] = "Twin" if number < 2 else "Other"
                item["ProviderIds"] = {"Tvdb": "100" if number < 2 else "101"}
            items.append(item)
            membership[item["Id"]] = library
    store.publish(items, membership=membership, complete_libraries=[LIB, LIB2, third])
    backend.reconcile()
    kodi.calls.clear()
    store.publish([], library=LIB)
    planned = []
    plan = patch.Applier.plan

    def recording(self, record, repair):
        planned.append(record.item_id)
        return plan(self, record, repair)

    patch.Applier.plan = recording
    try:
        backend.reconcile()
    finally:
        patch.Applier.plan = plan
    assert not store.pending()
    # The twin in the second library and its children were read again; the
    # unrelated show of the third was left alone.
    twin = {i["Id"] for i in show_bundle(SHOW2)}
    assert set(planned) == twin


def pictured_show():
    items = show_bundle(episodes=2, seasons=(1, 2)) + [episode("ea21", SHOW, 2, 1)]
    for item in items:
        if item["Type"] == "Season":
            item["ImageTags"] = {"Primary": "tag-%d" % item["IndexNumber"]}
    return items


def test_season_art_is_filed_with_the_show_and_costs_no_setter(store, backend, kodi):
    """The show's listing offers each season's art under its number and the
    scanner files it with the show, so a first import sends a season
    nothing. An art change afterwards is the setter's."""
    store.publish(pictured_show(), library=LIB)
    backend.reconcile()
    assert not store.pending()
    seasons = {r["season"]: r for r in kodi.rows["Season"].values()}
    assert seasons[1]["art"]["poster"].endswith("Images/Primary?tag=tag-1")
    assert seasons[2]["art"]["poster"].endswith("Images/Primary?tag=tag-2")
    assert not methods(kodi, "VideoLibrary.SetSeasonDetails")
    assert store.mapping(SHOW[:4] + "s1").kodi_id == seasons[1]["seasonid"]
    changed = season(SHOW[:4] + "s1", SHOW, 1, ImageTags={"Primary": "newer"})
    store.publish([changed])
    backend.reconcile()
    assert not store.pending()
    (sent,) = methods(kodi, "VideoLibrary.SetSeasonDetails")
    assert sent["art"]["poster"].endswith("Images/Primary?tag=newer")


def test_season_art_kodi_did_not_file_is_patched(store, backend, kodi):
    """Kodi's artwork level decides what the scanner takes from a listing;
    a season row left without its art differs and gets its setter."""
    kodi.files_season_art = False
    store.publish(pictured_show(), library=LIB)
    backend.reconcile()
    assert not store.pending()
    assert len(methods(kodi, "VideoLibrary.SetSeasonDetails")) == 2
    seasons = {r["season"]: r for r in kodi.rows["Season"].values()}
    assert seasons[1]["art"]["poster"].endswith("Images/Primary?tag=tag-1")


def test_a_seasons_plot_rides_with_its_show_and_is_patched_when_it_moves(
    store, backend, kodi
):
    """The show's listing files each season's plot (addSeason), so a first
    import sends a season nothing. A plot the server changes afterwards is
    the season's own setter's (kontell/xbmc #6) and refreshes no show; an
    emptied one is no opinion, since the setter keeps the stored plot."""
    items = show_bundle(seasons=(1,))
    items[1]["Overview"] = "An arc"
    store.publish(items, library=LIB)
    backend.reconcile()
    assert not store.pending()
    (row,) = kodi.rows["Season"].values()
    assert row["plot"] == "An arc"
    assert not methods(kodi, "VideoLibrary.SetSeasonDetails")
    kodi.calls.clear()
    store.publish([season(SHOW[:4] + "s1", SHOW, 1, Overview="Another arc")])
    backend.reconcile()
    assert not store.pending()
    (sent,) = methods(kodi, "VideoLibrary.SetSeasonDetails")
    assert sent["plot"] == "Another arc"
    assert row["plot"] == "Another arc"
    assert not methods(kodi, "VideoLibrary.RefreshTVShow")
    kodi.calls.clear()
    store.publish([season(SHOW[:4] + "s1", SHOW, 1, Overview="")])
    backend.reconcile()
    assert not store.pending()
    assert not methods(kodi, "VideoLibrary.SetSeasonDetails")


def test_a_favourite_episode_carries_its_tag(store, backend, kodi):
    """Kodi 23 keeps an episode's tags (kontell/xbmc #12): the scan files
    the favourite's tag, and a change on the server is patched in and out
    with the episode's setter."""
    items = show_bundle(episodes=2)
    items[2]["UserData"] = {"IsFavorite": True}
    store.publish(items, library=LIB)
    backend.reconcile()
    assert not store.pending()
    rows = kodi.owned("Episode")
    assert "Favorite episodes" in rows["ea11"]["tag"]
    assert "Favorite episodes" not in rows["ea12"]["tag"]
    assert not methods(kodi, "VideoLibrary.SetEpisodeDetails")
    store.publish(
        [
            episode("ea11", UserData={"IsFavorite": False}),
            episode("ea12", number=2, UserData={"IsFavorite": True}),
        ]
    )
    backend.reconcile()
    assert not store.pending()
    rows = kodi.owned("Episode")
    assert "Favorite episodes" not in rows["ea11"]["tag"]
    assert "Favorite episodes" in rows["ea12"]["tag"]
    # No row carries a tag for its library: the nodes filter on its folder.
    assert not any(
        t.startswith("kofin.library.") for r in rows.values() for t in r["tag"]
    )


def test_a_library_filed_with_its_tag_loses_it_at_the_next_pass(store, backend, kodi):
    """A build before serializer 6 put ``kofin.library.<id>`` on every row
    and stamped its feature set alone. The next pass compares every row,
    takes that tag off and keeps a tag the user added, and stamps the
    serializer, so the pass after compares only what it is handed."""
    import json

    store.publish([movie("a"), movie("b")] + show_bundle(episodes=1), library=LIB)
    backend.setup()
    backend.reconcile()
    assert not store.pending()
    assert store.serializer_applied() == metadata.SERIALIZER
    old = metadata.LIBRARY_TAG_PREFIX + LIB
    kinds = ("Movie", "Series", "Episode")
    for kind in kinds:
        for row in kodi.owned(kind).values():
            row["tag"] = sorted(set(row.get("tag", [])) | {old})
    kodi.owned("Movie")["a"]["tag"].append("Mine")
    with private.Database() as db:
        db.cursor.execute(
            "UPDATE api_features SET features=? WHERE namespace=?",
            (json.dumps(sorted(backend.features)), store.namespace),
        )
    assert store.features_applied() == backend.features
    assert store.serializer_applied() is None
    backend.reconcile()
    assert not store.pending()
    assert not any(
        tag.startswith(metadata.LIBRARY_TAG_PREFIX)
        for kind in kinds
        for row in kodi.owned(kind).values()
        for tag in row.get("tag", [])
    )
    assert "Mine" in kodi.owned("Movie")["a"]["tag"]
    assert store.serializer_applied() == metadata.SERIALIZER
    kodi.calls.clear()
    backend.reconcile()
    assert not methods(kodi, "VideoLibrary.SetMovieDetails")
    assert not methods(kodi, "VideoLibrary.GetMovieDetails")


def test_a_feature_that_shapes_no_row_has_none_compared(
    store, backend, kodi, monkeypatch
):
    """Gaining one (a Kodi upgrade, or the first build to ask for it) is no
    reason to compare the library; gaining any other is."""
    shaping = capabilities.ALL - capabilities.SHAPES_NO_ROW
    features = [shaping]
    monkeypatch.setattr(capabilities, "features", lambda: features[0])
    store.publish([movie("a"), movie("b")] + show_bundle(episodes=1), library=LIB)
    backend.setup()
    backend.reconcile()
    assert not store.pending()
    assert store.features_applied() == shaping

    def asked():
        kodi.calls.clear()
        backend.reconcile()
        return [method for method, _params in kodi.calls]

    idle = asked()
    features[0] = capabilities.ALL
    assert asked() == idle
    assert store.features_applied() == shaping
    features[0] = capabilities.ALL - {"season_plot"}
    assert asked() != idle


def test_a_small_scope_wanted_whole_is_read_in_one_listing(store, backend, kodi):
    """A first import compares every row, and a show below the prefetch
    floor is read in one listing, not a details call a row."""
    store.publish(show_bundle(episodes=6, seasons=(1, 2)), library=LIB)
    backend.reconcile()
    assert not store.pending()
    assert not methods(kodi, "VideoLibrary.GetEpisodeDetails")
    # One changed episode of the six is still read by its id, not by
    # listing the show in full.
    kodi.calls.clear()
    store.publish([episode("ea11", Overview="edited")])
    backend.reconcile()
    assert not store.pending()
    assert methods(kodi, "VideoLibrary.GetEpisodeDetails")


def test_episode_and_show_removals_confirm_by_the_stored_id(store, backend, kodi):
    """A mapped episode is removed by the id stored for it. An episode whose
    show is leaving in the same pass is a child of that show: the show's
    removal takes it, and it is not listed or removed on its own."""
    store.publish(
        show_bundle(episodes=3) + show_bundle(SHOW2, episodes=1, prefix="f"),
        library=LIB,
    )
    backend.reconcile()
    kodi.calls.clear()
    store.publish([], removed=["ea13"])
    backend.reconcile()
    assert len(methods(kodi, "VideoLibrary.RemoveEpisode")) == 1
    assert methods(kodi, "VideoLibrary.GetEpisodeDetails")
    assert not methods(kodi, "VideoLibrary.GetEpisodes")
    assert not methods(kodi, "Files.GetFileDetails")
    assert set(kodi.owned("Episode")) == {"ea11", "ea12", "fb21"}
    assert not store.pending()
    show_id = store.mapping(SHOW2).kodi_id
    kodi.calls.clear()
    store.publish([], removed=[SHOW2, "fb21", SHOW2[:4] + "s1"])
    backend.reconcile()
    assert len(methods(kodi, "VideoLibrary.RemoveTVShow")) == 1
    assert methods(kodi, "VideoLibrary.GetTVShowDetails")
    assert not methods(kodi, "VideoLibrary.GetTVShows")
    assert not methods(kodi, "VideoLibrary.RemoveEpisode")
    assert not methods(kodi, "VideoLibrary.GetEpisodeDetails")
    # One probe for episodes another source filed on the row. None here, so
    # no source is asked.
    assert [
        p.get("tvshowid")
        for p in methods(kodi, "VideoLibrary.GetEpisodes")
        if (p.get("filter") or {}).get("operator") == "doesnotcontain"
    ] == [show_id]
    assert not methods(kodi, "Files.GetSources")
    assert not methods(kodi, "Files.GetFileDetails")
    assert set(kodi.owned("Series")) == {SHOW}
    assert paths.show_dir(store.namespace, LIB, SHOW2) not in kodi.bindings
    assert paths.show_dir(store.namespace, LIB, SHOW2) not in store.bindings()
    assert not kodi.rows["Season"] or all(
        r["tvshowid"] == kodi.owned("Series")[SHOW]["tvshowid"]
        for r in kodi.rows["Season"].values()
    )
    assert not store.pending()


def test_a_mapped_movie_and_music_video_leave_by_their_stored_id(store, backend, kodi):
    store.publish([movie(), movie("b"), musicvideo()], library=LIB)
    backend.reconcile()
    kodi.calls.clear()
    store.publish([], removed=["a"])
    backend.reconcile()
    assert len(methods(kodi, "VideoLibrary.RemoveMovie")) == 1
    assert methods(kodi, "VideoLibrary.GetMovieDetails")
    # The movie's folder is listed for version rows; the library is not.
    assert folder_listings(kodi) == [paths.movie_dir(store.namespace, LIB, "a")]
    assert not methods(kodi, "Files.GetFileDetails")
    assert set(kodi.owned("Movie")) == {"b"}
    assert not store.pending()
    kodi.calls.clear()
    store.publish([], removed=["m"])
    backend.reconcile()
    assert len(methods(kodi, "VideoLibrary.RemoveMusicVideo")) == 1
    assert methods(kodi, "VideoLibrary.GetMusicVideoDetails")
    assert not methods(kodi, "VideoLibrary.GetMusicVideos")
    assert not methods(kodi, "Files.GetFileDetails")
    assert kodi.owned("MusicVideo") == {}
    assert not store.pending()


def folder_listings(kodi):
    """The path each VideoLibrary.GetMovies call was filtered on."""
    return [p["filter"]["value"] for p in methods(kodi, "VideoLibrary.GetMovies")]


def test_a_removal_kodi_could_not_answer_for_stays_pending(
    store, backend, kodi, monkeypatch
):
    """An id Kodi refuses is a row that is gone. A read Kodi could not
    answer says nothing about the row: before the call the row is not
    removed, after it the removal is not confirmed, and either way the
    removal stays pending for the next pass."""
    from kofin.core import kodirpc

    store.publish([movie(), movie("b"), movie("c")], library=LIB)
    backend.reconcile()
    answered = kodirpc.call
    unreachable = {"before": False}

    def call(method, params=None):
        if method == "VideoLibrary.GetMovieDetails" and (
            unreachable["before"] or methods(kodi, "VideoLibrary.RemoveMovie")
        ):
            return kodirpc.FAILED
        return answered(method, params)

    monkeypatch.setattr(kodirpc, "call", call)
    unreachable["before"] = True
    kodi.calls.clear()
    store.publish([], removed=["a"])
    with pytest.raises(RuntimeError, match="could not be asked"):
        backend.reconcile()
    assert not methods(kodi, "VideoLibrary.RemoveMovie")
    assert store.state("a").status == "pending"
    unreachable["before"] = False
    kodi.calls.clear()
    with pytest.raises(RuntimeError, match="could not be asked"):
        backend.reconcile()
    assert len(methods(kodi, "VideoLibrary.RemoveMovie")) == 1
    assert store.state("a").status == "pending"
    monkeypatch.setattr(kodirpc, "call", answered)
    backend.reconcile()
    assert not store.pending()
    assert set(kodi.owned("Movie")) == {"b", "c"}


def test_one_removal_asks_for_a_survivor_not_every_placement(
    store, backend, kodi, monkeypatch
):
    """One movie of a library that still has another is not a clear. The
    decision is one survivor row; the catalogue is not read whole, and a
    song of the same library is not what keeps it."""
    from kofin.sync.backends.api.store import Store

    store.publish([movie(), movie("b")] + album_bundle(songs=1), library=LIB)
    backend.reconcile()
    songs = dict(kodi.songs)
    wholes = []
    survivors = []
    entries_at = Store.entries_at
    has_survivor = Store.has_survivor
    monkeypatch.setattr(
        Store,
        "entries_at",
        lambda self, generation: wholes.append(generation)
        or entries_at(self, generation),
    )
    monkeypatch.setattr(
        Store,
        "has_survivor",
        lambda self, *args, **kwargs: survivors.append(args)
        or has_survivor(self, *args, **kwargs),
    )
    kodi.calls.clear()
    store.publish([], removed=["a"])
    backend.reconcile()
    assert wholes == [] and survivors
    # The movie's own folder is unbound. A library clear is the root, remove.
    assert not [
        params
        for params in methods(kodi, "VideoLibrary.SetSourceContent")
        if params.get("clearmode") == "remove"
    ]
    assert folder_listings(kodi) == [paths.movie_dir(store.namespace, LIB, "a")]
    assert not methods(kodi, "Files.GetFileDetails")
    assert len(methods(kodi, "VideoLibrary.RemoveMovie")) == 1
    assert set(kodi.owned("Movie")) == {"b"}
    assert kodi.songs == songs
    assert not store.pending()


def test_a_library_of_movies_and_songs_clears_its_video(store, backend, kodi):
    """Songs are not video rows. A library whose every movie is leaving
    still clears in one call, and the songs stay."""
    store.publish([movie(), movie("b")] + album_bundle(songs=1), library=LIB)
    backend.reconcile()
    songs = dict(kodi.songs)
    assert songs
    kodi.calls.clear()
    store.publish([], removed=["a", "b"])
    backend.reconcile()
    assert methods(kodi, "VideoLibrary.SetSourceContent") == [
        {
            "path": paths.library_root(store.namespace, LIB),
            "content": "none",
            "clearmode": "remove",
            "refresh": False,
        }
    ]
    assert kodi.owned("Movie") == {}
    assert kodi.songs == songs
    assert not store.pending()


def test_an_empty_forget_opens_no_transaction(store, monkeypatch):
    """A removal that settled nothing still calls forget_many. An empty
    batch opens no connection and no transaction."""
    from kofin.sync.backends.api import store as store_module

    opened = []
    database = store_module.Database

    def spy(*args, **kwargs):
        opened.append(1)
        return database(*args, **kwargs)

    monkeypatch.setattr(store_module, "Database", spy)
    assert store.forget_many([]) == 0
    assert opened == []


def test_unnumbered_special_and_empty_season_apply_without_a_row(store, backend, kodi):
    items = show_bundle() + [
        episode("ea19", season_number=0, number=0),
        season(SHOW[:4] + "s0", SHOW, 0, Name="Specials"),
        season(SHOW[:4] + "s7", SHOW, 7, Name="Unaired"),
    ]
    store.publish(items, library=LIB)
    backend.reconcile()
    assert "ea19" not in kodi.owned("Episode")
    assert not store.pending()
    assert store.mapping("ea19").kodi_id is None
    # Nor is the unnumbered special a reason to scan again.
    kodi.scanned.clear()
    store.publish([episode("ea19", season_number=0, number=0, Overview="edit")])
    backend.reconcile()
    assert kodi.scanned == [] and not store.pending()
    # The specials season holds only the unnumbered episode; season 7
    # holds nothing. Neither is visible to GetSeasons, so neither is a row.
    assert store.mapping(SHOW[:4] + "s0").kodi_id is None
    assert store.mapping(SHOW[:4] + "s7").kodi_id is None
    assert store.mapping(SHOW[:4] + "s1").kodi_id is not None


def test_a_shows_episodes_are_read_once_for_all_its_seasons(
    store, backend, kodi, monkeypatch
):
    """Whether a season has an importable episode is asked per season and
    answered from the show's episodes; they are read once a show, not once
    a season."""
    from kofin.sync.backends.api.patch import Applier

    items = show_bundle(episodes=2, seasons=(1, 2, 3, 0)) + [
        episode("ea31", SHOW, 3, 1),
        episode("ea19", season_number=0, number=0),
    ]
    store.publish(items, library=LIB)
    reads = []
    records = store.records

    def counting(*args, **kwargs):
        if kwargs.get("kind") == "Episode" and kwargs.get("parent_id") == SHOW:
            reads.append(1)
        return records(*args, **kwargs)

    monkeypatch.setattr(store, "records", counting)
    applier = Applier(backend)
    seasons = {
        r.item["IndexNumber"]: r
        for r in records(kind="Season", parent_id=SHOW).values()
    }
    # Season 2 has no episode at all; the specials only an unnumbered one.
    assert [applier.season_has_episodes(seasons[n]) for n in (1, 2, 3, 0)] == [
        True,
        False,
        True,
        False,
    ]
    assert len(reads) == 1


def test_a_large_video_scan_runs_without_actor_thumbnails_and_gives_them_back(
    store, backend, kodi
):
    """With "Download actor thumbnails" on, Kodi's scanner queues a texture
    job for every cast member of every item it files. A scan of many rows
    runs with the setting off and restores it; a few rows are not worth it,
    and a setting the user has off stays off."""
    kodi.settings[native.ACTOR_THUMBS_SETTING] = True
    backend.setup()
    store.publish([movie(), movie("b")], library=LIB)
    backend.reconcile()
    assert kodi.scan_actor_thumbs == [True]
    many = [movie("%03x" % n) for n in range(0x100, 0x100 + native.ACTOR_THUMBS_FLOOR)]
    store.publish([movie(), movie("b")] + many, library=LIB)
    backend.reconcile()
    assert kodi.scan_actor_thumbs[1:] and not any(kodi.scan_actor_thumbs[1:])
    assert kodi.settings[native.ACTOR_THUMBS_SETTING] is True
    assert store.held_settings() == {}
    assert len(kodi.owned("Movie")) == len(many) + 2

    kodi.settings[native.ACTOR_THUMBS_SETTING] = False
    kodi.scan_actor_thumbs.clear()
    more = [movie("%03x" % n) for n in range(0x300, 0x300 + native.ACTOR_THUMBS_FLOOR)]
    store.publish([movie(), movie("b")] + many + more, library=LIB)
    backend.reconcile()
    assert kodi.scan_actor_thumbs and not any(kodi.scan_actor_thumbs)
    assert kodi.settings[native.ACTOR_THUMBS_SETTING] is False
    assert store.held_settings() == {}


def test_a_refused_restore_costs_neither_the_pass_nor_the_record(
    store, backend, kodi, monkeypatch
):
    """A held value Kodi will not take back (a Kodi going down, a setting a
    later Kodi dropped) is asked again at every pass; it never fails one,
    and it does not keep another held setting from going back."""
    kodi.settings[native.ACTOR_THUMBS_SETTING] = False
    backend.setup()
    store.hold_setting("videolibrary.gone", True)
    store.hold_setting(native.ACTOR_THUMBS_SETTING, True)
    real = native.rpc

    def refusing(method, params=None):
        if method == "Settings.SetSettingValue" and (
            params["setting"] == "videolibrary.gone"
        ):
            raise RuntimeError("Kodi refused " + method)
        return real(method, params)

    monkeypatch.setattr(native, "rpc", refusing)
    store.publish([movie()], library=LIB)
    backend.reconcile()
    assert not store.pending() and len(kodi.owned("Movie")) == 1
    assert kodi.settings[native.ACTOR_THUMBS_SETTING] is True
    assert store.held_settings() == {"videolibrary.gone": True}


def test_held_settings_read_a_store_made_before_the_table_existed(store):
    """A profile from an earlier build has no api_held table; the first
    thing a pass does with it is read it."""
    with private.Database() as db:
        db.cursor.execute("DROP TABLE IF EXISTS api_held")
    assert store.held_settings() == {}
    with private.Database() as db:
        db.cursor.execute("DROP TABLE IF EXISTS api_held")
    store.hold_setting("videolibrary.actorthumbs", True)
    assert store.held_settings() == {"videolibrary.actorthumbs": True}
    store.release_setting("videolibrary.actorthumbs")
    assert store.held_settings() == {}


def test_a_refused_settings_call_never_costs_the_scan(
    store, backend, kodi, monkeypatch
):
    """The hold shortens a scan; it is never a reason not to run one."""
    kodi.settings[native.ACTOR_THUMBS_SETTING] = True
    backend.setup()
    real = native.rpc

    def refusing(method, params=None):
        if method == "Settings.GetSettingValue":
            raise RuntimeError("Kodi refused " + method)
        return real(method, params)

    monkeypatch.setattr(native, "rpc", refusing)
    many = [movie("%03x" % n) for n in range(0x100, 0x100 + native.ACTOR_THUMBS_FLOOR)]
    store.publish(many, library=LIB)
    backend.reconcile()
    assert len(kodi.owned("Movie")) == len(many)
    assert kodi.settings[native.ACTOR_THUMBS_SETTING] is True
    assert store.held_settings() == {}


def test_a_setting_held_by_a_scan_that_never_ended_is_given_back(
    store, backend, kodi, monkeypatch
):
    """Kodi stopped mid-scan: the record of the user's value outlives it,
    the next pass restores it, and a hold found already recorded keeps the
    first value, which was the user's."""
    kodi.settings[native.ACTOR_THUMBS_SETTING] = True
    backend.setup()
    store.publish(
        [movie("%03x" % n) for n in range(0x100, 0x100 + native.ACTOR_THUMBS_FLOOR)],
        library=LIB,
    )

    def dies(*args, **kwargs):
        raise KeyboardInterrupt("Kodi went away")

    with monkeypatch.context() as patch:
        patch.setattr(backend, "scan", dies)
        patch.setattr(Native, "restore_settings", lambda self: None)
        with pytest.raises(KeyboardInterrupt):
            backend.reconcile()
    assert kodi.settings[native.ACTOR_THUMBS_SETTING] is False
    assert store.held_settings() == {native.ACTOR_THUMBS_SETTING: True}
    # The pass's own value, read after the hold, never replaces the user's.
    store.hold_setting(native.ACTOR_THUMBS_SETTING, False)
    assert store.held_settings() == {native.ACTOR_THUMBS_SETTING: True}

    backend.restore_settings()
    assert kodi.settings[native.ACTOR_THUMBS_SETTING] is True
    assert store.held_settings() == {}


def test_a_hold_kodi_refused_leaves_no_record_behind(store, backend, kodi, monkeypatch):
    """The record is written before the setter, so a Kodi stopped between
    the two still gets its value back. When the setter is refused Kodi keeps
    its value and nothing is held, so a later start gives nothing back over
    a change the user made in between."""
    kodi.settings[native.ACTOR_THUMBS_SETTING] = True
    backend.setup()
    real = native.rpc

    def refusing(method, params=None):
        if method == "Settings.SetSettingValue":
            raise RuntimeError("Kodi refused " + method)
        return real(method, params)

    with monkeypatch.context() as patch:
        patch.setattr(native, "rpc", refusing)
        with backend.without_actor_thumbs(native.ACTOR_THUMBS_FLOOR):
            assert store.held_settings() == {}
    assert store.held_settings() == {}
    # The user turns it off; nothing of the pass's turns it back on.
    kodi.settings[native.ACTOR_THUMBS_SETTING] = False
    backend.restore_settings()
    assert kodi.settings[native.ACTOR_THUMBS_SETTING] is False
    assert backend.settings_owed is False


def test_a_refused_restore_is_asked_again_while_nothing_is_pending(
    store, backend, kodi, monkeypatch
):
    """A pass gives a held setting back when it starts, and none may come
    for hours. The library thread asks again on a pause of its own, and a
    refusal is a warning once, not once an attempt."""
    import time

    from kofin.sync.backends.api import library as library_module
    from tests.unit.apifixtures import Server, worker

    kodi.settings[native.ACTOR_THUMBS_SETTING] = False
    backend.setup()
    store.hold_setting(native.ACTOR_THUMBS_SETTING, True)
    real = native.rpc
    refuse = {"on": True}
    warnings = []
    monkeypatch.setattr(
        native.LOG, "warning", lambda msg, *args: warnings.append(msg % args)
    )

    def rpc(method, params=None):
        if method == "Settings.SetSettingValue" and refuse["on"]:
            raise RuntimeError("Kodi refused " + method)
        return real(method, params)

    monkeypatch.setattr(native, "rpc", rpc)
    backend.restore_settings()
    assert backend.settings_owed is True
    w = worker(store, Server({LIB: [movie()]}), [LIB], monkeypatch)
    w._bindings_due = float("inf")
    assert not store.has_pending()
    w.apply(backend)
    w.apply(backend)  # not every tick
    assert kodi.settings[native.ACTOR_THUMBS_SETTING] is False
    assert len(warnings) == 1
    assert (
        time.monotonic()
        < w._settings_due
        <= time.monotonic() + library_module.SETTINGS_RETRY
    )
    refuse["on"] = False
    w._settings_due = 0.0
    w.apply(backend)
    assert kodi.settings[native.ACTOR_THUMBS_SETTING] is True
    assert store.held_settings() == {} and backend.settings_owed is False
    # Nothing owed: the idle tick asks Kodi nothing.
    w._settings_due = 0.0
    monkeypatch.setattr(native, "rpc", lambda *a, **k: 1 / 0)
    w.apply(backend)


def test_collections_file_sets_at_import_and_patch_set_details(store, backend, kodi):
    store.publish(
        [
            movie(),
            movie("b"),
            movie("c"),
            boxset("box", "Trilogy", ["a", "b"], Overview="Three films"),
        ],
        library=LIB,
    )
    backend.reconcile()
    assert not store.pending()
    assert kodi.owned("Movie")["a"]["set"] == "Trilogy"
    assert kodi.owned("Movie")["c"]["set"] == ""
    assert not methods(kodi, "VideoLibrary.SetMovieDetails")
    sets = {r["title"]: r for r in kodi.rows["BoxSet"].values()}
    assert sets["Trilogy"]["plot"] == "Three films"
    assert store.mapping("box").kodi_id == sets["Trilogy"]["setid"]
    kodi.calls.clear()
    store.publish([boxset("box", "Trilogy", ["b", "c"], Overview="Three films")])
    store.invalidate({"a", "c"})
    backend.reconcile()
    assert kodi.owned("Movie")["a"]["set"] == ""
    assert kodi.owned("Movie")["c"]["set"] == "Trilogy"
    assert len(methods(kodi, "VideoLibrary.SetMovieDetails")) == 2
    kodi.calls.clear()
    store.publish([], library=LIB)
    backend.reconcile()
    # The set the library emptied goes with the removal (kontell/xbmc #3),
    # without a clean.
    assert not methods(kodi, "VideoLibrary.Clean")
    assert not kodi.rows["BoxSet"]
    assert not kodi.rows["Movie"]


def test_patches_travel_in_arrays_of_twenty_five(store, backend, kodi, monkeypatch):
    store.publish([movie("m%02d" % i) for i in range(30)], library=LIB)
    backend.reconcile()
    batches = []
    original = kodi.batch

    def counting(requests):
        batches.append(len(requests))
        return original(requests)

    from kofin.sync.backends.api import patch

    monkeypatch.setattr(patch, "rpc_batch", counting)
    store.publish(
        [movie("m%02d" % i, Overview="edited") for i in range(30)], library=LIB
    )
    backend.reconcile()
    # 30 setters as 25 + 5, each followed by its confirmation reads.
    assert batches == [25, 25, 5, 5]
    assert not store.pending()


def test_repair_updates_changed_id_and_preserves_local_art(store, backend, kodi):
    store.publish([movie()], library=LIB)
    backend.reconcile()
    row = kodi.rows["Movie"].pop(store.mapping("a").kodi_id)
    row["movieid"] = 400
    row["art"]["local"] = "image://https%3A%2F%2Ffixture.invalid%2Flocal.png/"
    kodi.rows["Movie"][400] = row
    backend.reconcile(repair=True)
    assert store.mapping("a").kodi_id == 400
    store.publish([movie(Overview="Changed")])
    backend.reconcile()
    assert (
        kodi.rows["Movie"][400]["art"]["local"] == "https://fixture.invalid/local.png"
    )
    assert kodi.rows["Movie"][400]["plot"] == "Changed"


def test_patch_failure_and_restart_does_not_duplicate_import(store, backend, kodi):
    store.publish([movie()], library=LIB)
    backend.reconcile()
    store.publish([movie(Overview="New")], library=LIB)
    kodi.fail = "VideoLibrary.SetMovieDetails"
    with pytest.raises(RuntimeError):
        backend.reconcile()
    assert store.state("a").applied == 1
    assert len(kodi.rows["Movie"]) == 1
    kodi.fail = ""
    backend.store = Store(store.namespace)
    backend.reconcile()
    assert store.state("a").applied == 2
    assert len(kodi.rows["Movie"]) == 1


def test_rpc_acceptance_without_patch_cannot_confirm(store, backend, kodi):
    store.publish([movie()], library=LIB)
    backend.reconcile()
    store.publish([movie(Overview="New")], library=LIB)
    kodi.accept_without_apply = True
    with pytest.raises(RuntimeError, match="readback differs"):
        backend.reconcile()
    assert store.state("a").applied == 1
    assert store.state("a").desired == 2


def test_a_row_filed_with_a_page_for_its_trailer_is_given_one_that_plays(
    store, backend, kodi, monkeypatch
):
    """Nothing pending names the row: the serializer's number has the next
    pass compare it, from the payload the catalogue holds already."""
    page = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    filed = [movie(RemoteTrailers=[{"Url": page}]), movie("b")]
    with monkeypatch.context() as earlier:
        earlier.setattr(metadata, "SERIALIZER", metadata.SERIALIZER - 1)
        earlier.setattr(
            metadata.listitems,
            "trailer_url",
            lambda item: next((t["Url"] for t in item.get("RemoteTrailers") or []), ""),
        )
        store.publish(filed, library=LIB)
        backend.reconcile()
    assert kodi.owned("Movie")["a"]["trailer"] == page
    kodi.calls.clear()
    backend.reconcile()
    assert kodi.owned("Movie")["a"]["trailer"].endswith("/play/?video_id=dQw4w9WgXcQ")
    assert len(methods(kodi, "VideoLibrary.SetMovieDetails")) == 1


def _never_keeps(kodi, monkeypatch, method, field):
    """A Kodi that answers OK to ``field`` and leaves the row as it was."""
    real = kodi._rpc

    def rpc(called, params=None):
        if called == method:
            params = {k: v for k, v in params.items() if k != field}
        return real(called, params)

    monkeypatch.setattr(kodi, "_rpc", rpc)


def test_a_field_kodi_does_not_keep_fails_one_pass_and_settles(
    store, backend, kodi, monkeypatch
):
    """The other rows are applied, the retry acknowledges the row with the
    field on record, and only a compare sends it again."""
    setter = "VideoLibrary.SetMovieDetails"
    warned = []
    monkeypatch.setattr(patch.LOG, "warning", lambda *a: warned.append(a[0] % a[1:]))
    store.publish([movie(), movie("b")], library=LIB)
    backend.reconcile()
    with monkeypatch.context() as refusing:
        _never_keeps(kodi, refusing, setter, "tagline")
        store.publish(
            [movie(Taglines=["New"]), movie("b", Overview="New")], library=LIB
        )
        with pytest.raises(RuntimeError, match="readback differs: tagline"):
            backend.reconcile()
        assert store.state("a").status == "pending"
        assert store.state("b").status == "applied"
        assert not warned
        backend.reconcile()
        assert not store.pending()
        assert store.mapping("a").applied["refused"] == {"tagline": '"" for "New"'}
        assert warned == [
            "Kodi does not keep the tagline sent for movie a; the row is left as it is"
        ]
        kodi.calls.clear()
        backend.reconcile()
        assert not methods(kodi, setter)
        # A repair compares every row: the field is sent again, once.
        backend.reconcile(repair=True)
        assert [p["movieid"] for p in methods(kodi, setter)] == [
            store.mapping("a").kodi_id
        ]
        # So does an edit of anything else, which lands.
        store.publish([movie(Taglines=["New"], Overview="Edited")], library=LIB)
        backend.reconcile()
        assert kodi.owned("Movie")["a"]["plot"] == "Edited"
        assert len(warned) == 1
    backend.reconcile(repair=True)
    assert kodi.owned("Movie")["a"]["tagline"] == "New"
    assert "refused" not in store.mapping("a").applied


@pytest.mark.parametrize(
    "field, server, ours, viewers",
    [
        ("tag", {"Tags": ["Old"]}, "Old", "Mine"),
        ("art", {"ImageTags": {"Logo": "l"}}, "clearlogo", "banner"),
        ("ratings", {"CommunityRating": 7.5}, "default", "mine"),
    ],
)
def test_what_kodi_does_not_take_off_stays_kofins_to_take_off(
    store, backend, kodi, monkeypatch, field, server, ours, viewers
):
    """A compare keeps what it takes for the viewer's, so an entry that came
    off the server alone would stay on the settled row for good."""
    store.publish([movie(**server)], library=LIB)
    backend.reconcile()
    row = kodi.owned("Movie")["a"]
    if field == "tag":
        row["tag"] = row["tag"] + [viewers]
    else:
        row[field] = dict(row[field], **{viewers: row[field][ours]})
    with monkeypatch.context() as refusing:
        _never_keeps(kodi, refusing, "VideoLibrary.SetMovieDetails", field)
        store.publish([movie()], library=LIB)
        with pytest.raises(RuntimeError, match="readback differs: %s is" % field):
            backend.reconcile()
        backend.reconcile()
        assert not store.pending()
        assert viewers not in store.mapping("a").applied["owned"][field]
        backend.reconcile(repair=True)
        assert {ours, viewers} <= set(kodi.owned("Movie")["a"][field])
    backend.reconcile(repair=True)
    left = set(kodi.owned("Movie")["a"][field])
    assert viewers in left and ours not in left
    assert ours not in store.mapping("a").applied["owned"][field]


def test_a_value_that_moves_between_two_tries_is_no_refusal(
    store, backend, kodi, monkeypatch
):
    """Something else writes the row: the field is sent until Kodi has read
    the same back twice, on the retry as on a later compare."""
    store.publish([movie()], library=LIB)
    backend.reconcile()
    _never_keeps(kodi, monkeypatch, "VideoLibrary.SetMovieDetails", "tagline")
    store.publish([movie(Taglines=["New"])], library=LIB)
    row = kodi.owned("Movie")["a"]
    for held in ("One", "Two"):
        row["tagline"] = held
        told = 'differs: tagline is "%s" for "New"' % held
        with pytest.raises(RuntimeError, match=told):
            backend.reconcile()
    backend.reconcile()
    assert store.mapping("a").applied["refused"] == {"tagline": '"Two" for "New"'}
    row["tagline"] = "Three"
    with pytest.raises(RuntimeError, match='differs: tagline is "Three"'):
        backend.reconcile(repair=True)
    backend.reconcile()
    assert not store.pending()


def test_what_kodi_reads_back_is_told_in_a_line():
    """The same text for the same value alone, and of a dict only what was
    sent: a poster Kodi took from elsewhere says nothing of the one it did
    not keep."""
    assert patch.told("2016-01-01", "20180915") == '"2016-01-01"'
    assert patch.told(None, "x") == "null"
    art = {"poster": "image://a/", "fanart": "image://b/"}
    assert patch.told(art, {"poster": "http://p"}) == '{"poster":"image://a/"}'
    long, other = "a plot " * 40, "a plot " * 40 + "!"
    assert patch.told(long, "") != patch.told(other, "")
    assert len(patch.told(long, "")) < 60


def test_a_new_payload_is_given_its_own_retry(store, backend, kodi, monkeypatch):
    store.publish([movie()], library=LIB)
    backend.reconcile()
    _never_keeps(kodi, monkeypatch, "VideoLibrary.SetMovieDetails", "tagline")
    for tagline in ("One", "Two"):
        store.publish([movie(Taglines=[tagline])], library=LIB)
        with pytest.raises(RuntimeError, match="readback differs: tagline"):
            backend.reconcile()


def test_another_value_for_a_field_once_refused_is_given_its_own_retry(
    store, backend, kodi, monkeypatch
):
    """Kodi reads back what it did for the last one, which it may have kept
    for a reason of that one's own."""
    store.publish([movie()], library=LIB)
    backend.reconcile()
    _never_keeps(kodi, monkeypatch, "VideoLibrary.SetMovieDetails", "tagline")
    for tagline in ("One", "Two"):
        store.publish([movie(Taglines=[tagline])], library=LIB)
        with pytest.raises(RuntimeError, match='is "" for "%s"' % tagline):
            backend.reconcile()
        backend.reconcile()
        assert not store.pending()
        refused = store.mapping("a").applied["refused"]
        assert refused == {"tagline": '"" for "%s"' % tagline}


@pytest.mark.parametrize(
    "field, edit",
    [
        (
            "lastplayed",
            {
                "UserData": {
                    "Played": True,
                    "PlayCount": 1,
                    "LastPlayedDate": "2026-03-04T05:06:07Z",
                }
            },
        ),
        ("uniqueid", {"ProviderIds": {"Imdb": "tt2"}}),
    ],
)
def test_play_state_and_ids_are_never_settled_without(
    store, backend, kodi, monkeypatch, field, edit
):
    """An acknowledged play state the row does not hold would read as the
    viewer's own edit, and the ids say whose row it is."""
    played = {"Played": True, "PlayCount": 1, "LastPlayedDate": "2020-01-02T03:04:05Z"}
    store.publish([movie(UserData=played)], library=LIB)
    backend.reconcile()
    _never_keeps(kodi, monkeypatch, "VideoLibrary.SetMovieDetails", field)
    store.publish([movie(**dict({"UserData": played}, **edit))], library=LIB)
    for _ in range(3):
        with pytest.raises(RuntimeError, match="readback differs: " + field):
            backend.reconcile()
    assert store.state("a").status == "pending"
    assert not store.local_pending()


def test_an_album_picture_kodi_does_not_keep_settles_too(
    store, backend, kodi, monkeypatch
):
    """The kinds confirmed by a listing of their library follow the rule."""
    store.publish(album_bundle(), library=LIB2)
    backend.reconcile()
    album_id = next(i["Id"] for i in album_bundle() if i["Type"] == "MusicAlbum")
    _never_keeps(kodi, monkeypatch, "AudioLibrary.SetAlbumDetails", "description")
    edited = [
        dict(i, Overview="New") if i["Type"] == "MusicAlbum" else i
        for i in album_bundle()
    ]
    store.publish(edited, library=LIB2)
    with pytest.raises(RuntimeError, match="readback differs: description"):
        backend.reconcile()
    backend.reconcile()
    assert not store.pending()
    assert list(store.mapping(album_id).applied["refused"]) == ["description"]


RELEASED = pytest.mark.parametrize(
    "make, kind", [(movie, "Movie"), (musicvideo, "MusicVideo")]
)


def _release(kodi, kind):
    row = next(iter(kodi.owned(kind).values()))
    return row["year"], row["premiered"]


@RELEASED
def test_a_date_sent_for_a_year_settles_as_its_year(store, backend, kodi, make, kind):
    """Jellyfin takes the number in a file's date tag for the year, and Kodi
    reads a year back only at four characters."""
    store.publish([make("a", ProductionYear=20180915)], library=LIB)
    backend.reconcile()
    assert not store.pending()
    assert _release(kodi, kind) == (2018, "")


@RELEASED
def test_a_year_the_server_drops_leaves_the_row(store, backend, kodi, make, kind):
    """Kodi ignores a year of 0, and an empty date leaves a bare year."""
    store.publish([make("a", ProductionYear=2018)], library=LIB)
    backend.reconcile()
    assert _release(kodi, kind) == (2018, "")
    store.publish([make("a")], library=LIB)
    backend.reconcile()
    assert not store.pending()
    assert _release(kodi, kind) == (0, "")


@RELEASED
@pytest.mark.parametrize("year", [2019, None])
def test_a_date_the_server_drops_gives_way_to_its_year(
    store, backend, kodi, make, kind, year
):
    """A full date outranks a year sent after it, so it is cleared first."""
    dated = make("a", ProductionYear=2018, PremiereDate="2018-09-15T00:00:00Z")
    store.publish([dated], library=LIB)
    backend.reconcile()
    assert _release(kodi, kind) == (2018, "2018-09-15")
    store.publish([make("a", ProductionYear=year)], library=LIB)
    backend.reconcile()
    assert not store.pending()
    assert _release(kodi, kind) == (year or 0, "")


@RELEASED
def test_a_release_that_did_not_move_clears_nothing(store, backend, kodi, make, kind):
    """The one date the server dropped while the year still holds costs no
    call of its own, and neither does a new year on a bare one."""
    setter = "VideoLibrary.Set%sDetails" % kind
    dated = make("a", ProductionYear=2018, PremiereDate="2018-09-15T00:00:00Z")
    store.publish([dated], library=LIB)
    backend.reconcile()
    store.publish([make("a", ProductionYear=2018, Overview="New")], library=LIB)
    backend.reconcile()
    assert len(methods(kodi, setter)) == 1
    assert _release(kodi, kind) == (2018, "2018-09-15")
    store.publish([make("b", ProductionYear=2018)], library=LIB2)
    backend.reconcile()
    kodi.calls.clear()
    store.publish([make("b", ProductionYear=2019)], library=LIB2)
    backend.reconcile()
    assert len(methods(kodi, setter)) == 1
    assert not store.pending()


def test_stale_native_id_never_removes_foreign_content(store, backend, kodi):
    store.publish([movie(), movie("b")], library=LIB)
    backend.reconcile()
    native_id = store.mapping("a").kodi_id
    kodi.rows["Movie"][native_id].update(file="/foreign.mkv", uniqueid={})
    store.publish([], removed=["a"])
    # The id names someone else's row: our item is gone from the scope,
    # so the removal is acknowledged and the foreign row is never touched.
    backend.reconcile()
    assert native_id in kodi.rows["Movie"]
    assert not methods(kodi, "VideoLibrary.RemoveMovie")
    assert not store.pending()


def test_unconfirmed_removal_stays_pending(store, backend, kodi):
    store.publish([movie(), movie("b")], library=LIB)
    backend.reconcile()
    store.publish([], removed=["a"])
    kodi.accept_without_apply = True
    with pytest.raises(RuntimeError, match="removal not confirmed"):
        backend.reconcile()
    assert store.state("a").status == "pending"
    kodi.accept_without_apply = False
    backend.reconcile()
    assert not store.pending()
    assert len(kodi.rows["Movie"]) == 1


SQL_BUILD = "plugin://plugin.video.kofin/" + LIB + "/"


@pytest.mark.parametrize(
    "table,row",
    [
        # The SQL build's video rows, under the add-on's plugin URL.
        ("Movie", {"movieid": 900, "file": SQL_BUILD + "?id=a&mode=play"}),
        ("Series", {"tvshowid": 900, "file": SQL_BUILD + SHOW + "/"}),
        ("MusicVideo", {"musicvideoid": 900, "file": SQL_BUILD + "?id=m&mode=play"}),
        # Its songs: there when transcoded, else at the server's stream URL.
        ("songs", {"songid": 900, "file": SQL_BUILD + "s1/stream.mp3?mode=play&id=s1"}),
        (
            "songs",
            {
                "songid": 900,
                "file": "http://server:8096/Audio/s1/stream.mp3?static=true",
            },
        ),
    ],
)
def test_first_run_gate_refuses_what_an_earlier_kofin_filed(
    store, backend, kodi, table, row
):
    """Those rows are in no catalogue: an import beside them files every
    item twice, and nothing would ever take the first copy away."""
    held = kodi.songs if table == "songs" else kodi.rows[table]
    held[900] = dict(row, uniqueid={}, albumid=0)
    with pytest.raises(EarlierLibrary, match="earlier Kofin"):
        backend.setup()
    assert not store.prepared()
    held.clear()
    backend.setup()
    assert store.prepared() == store.namespace


def test_first_run_gate_adopts_rows_under_the_profiles_own_key(store, backend, kodi):
    """kofin.db lost with Kodi's rows kept: the rows under this account's
    own key are this profile's, and the import files them again in place."""
    kodi.rows["Movie"][900] = {
        "movieid": 900,
        "file": paths.BASE + store.namespace + "/" + LIB + "/movies/a/a.mkv",
        "uniqueid": {},
    }
    backend.setup()
    assert store.prepared() == store.namespace


def test_first_run_gate_refuses_another_accounts_rows_with_its_own_message(
    store, backend, kodi
):
    kodi.rows["Movie"][900] = {
        "movieid": 900,
        "file": paths.BASE + "f" * 32 + "/" + LIB + "/movies/a/a.mkv",
        "uniqueid": {},
    }
    with pytest.raises(BackendMismatch, match="another account") as raised:
        backend.setup()
    assert not isinstance(raised.value, EarlierLibrary)
    assert not store.prepared()


def test_a_login_under_another_namespace_retires_the_previous_owner(
    store, backend, kodi
):
    """Another account's catalogue is not refused: its libraries leave Kodi
    through the normal whole-library removal, its rows leave kofin.db, and
    the setup row names the new account, whose sync then starts on an empty
    Kodi."""
    backend.setup()
    membership = {}
    items = []
    for library, show_id in ((LIB, SHOW), (LIB2, SHOW2)):
        for item in show_bundle(show_id) + [movie("m" + library[0])]:
            items.append(item)
            membership[item["Id"]] = library
    collection = boxset("set1", "Set One", ["m" + LIB[0]])
    store.publish(
        items + [collection],
        membership=membership,
        complete_libraries=[LIB, LIB2],
        complete_boxsets=True,
    )
    backend.reconcile()
    assert len(kodi.owned("Series")) == 2 and len(kodi.owned("Movie")) == 2
    assert kodi.rows["BoxSet"]
    kodi.calls.clear()
    other = Native(Store(namespace("another", "user")))
    other.setup()
    assert not kodi.rows["BoxSet"]
    clears = methods(kodi, "VideoLibrary.SetSourceContent")
    assert sorted(c["path"] for c in clears) == sorted(
        paths.library_root(store.namespace, lib) for lib in (LIB, LIB2)
    )
    assert all(c["clearmode"] == "remove" for c in clears)
    assert not kodi.owned("Series") and not kodi.owned("Movie")
    assert store.all_libraries() == [] and not store.pending()
    assert other.store.prepared() == other.key
    # The new account's own gate now sees an empty Kodi and keeps the catalogue.
    other.setup()
    assert other.store.prepared() == other.key


def test_a_previous_owner_whose_rows_stay_keeps_the_catalogue(
    store, backend, kodi, monkeypatch
):
    """A removal that fails leaves the rows in place: the catalogue stays
    the previous account's and the new account's sync is off with the reason."""
    from kofin.sync.backends.api import removal

    backend.setup()
    store.publish([movie("m1")], membership={"m1": LIB}, complete_libraries=[LIB])
    backend.reconcile()
    assert kodi.owned("Movie")

    def failing(*args, **kwargs):
        raise RuntimeError("Failed to execute method.")

    monkeypatch.setattr(removal, "remove", failing)
    other = Native(Store(namespace("another", "user")))
    with pytest.raises(BackendMismatch, match="previous account"):
        other.setup()
    assert store.prepared() == store.namespace
    assert kodi.owned("Movie")
    assert store.has_pending()


def test_a_library_that_is_not_kofins_is_no_reason_to_refuse(store, backend, kodi):
    """A profile with files of its own, or another add-on's library, syncs
    like any other: a row is ours by its URL and its unique id, and one
    that is neither is left as it was through the import and the removal,
    whether it was there before the first sync or came after it."""
    theirs = {
        "Movie": {
            900: {"movieid": 900, "file": "/films/Local (2001)/Local.mkv"},
            901: {
                "movieid": 901,
                "file": "plugin://plugin.video.composite_for_plex/library/movies/1",
            },
        },
        "Series": {902: {"tvshowid": 902, "file": "smb://nas/tv/Their show/"}},
    }
    for table, rows in theirs.items():
        for row in rows.values():
            row.update(uniqueid={"imdb": "tt%d" % len(row["file"])}, title="Theirs")
        kodi.rows[table].update(copy.deepcopy(rows))
    # A file of their own that looks a little like the SQL build's songs.
    kodi.songs[903] = {
        "songid": 903,
        "file": "/music/Audio/Band/Record/stream.of.thought.mp3",
        "albumid": 0,
    }
    backend.setup()
    assert store.prepared() == store.namespace
    store.publish([movie()], library=LIB)
    backend.reconcile()
    assert not store.pending()
    assert set(kodi.owned("Movie")) == {"a"}
    store.publish([], library=LIB)
    backend.reconcile()
    assert not store.pending()
    assert kodi.owned("Movie") == {}
    for table, rows in theirs.items():
        assert kodi.rows[table] == rows
    assert set(kodi.songs) == {903}


def test_expected_userdata_scoped_by_generation_and_expiry(store, monkeypatch):
    store.publish([movie()], library=LIB)
    store.expect("a", 1, {"playcount": 3})
    assert store.is_echo("a", "playcount", 3)
    assert not store.is_echo("a", "playcount", 0)
    store.publish([movie(Overview="second")], library=LIB)
    assert not store.is_echo("a", "playcount", 3)
    store.expect("a", 2, {"playcount": 3})
    monkeypatch.setattr("kofin.sync.backends.api.store.time.time", lambda: 10**12)
    assert not store.is_echo("a", "playcount", 3)


def test_real_local_edit_is_preserved_during_server_refresh(store, backend, kodi):
    store.publish([movie()], library=LIB)
    backend.reconcile()
    native_id = store.mapping("a").kodi_id
    kodi.rows["Movie"][native_id]["playcount"] = 3
    store.publish([movie(People=[{"Type": "Actor", "Name": "Another actor"}])])
    backend.reconcile()
    assert store.local_pending() == [("a", {"playcount": 3})]
    assert store.state("a").applied == 1
    assert kodi.rows["Movie"][native_id]["playcount"] == 3


PLAYED = {"Played": True, "PlayCount": 2, "PlaybackPositionTicks": 0}
UNPLAYED = {"Played": False, "PlayCount": 2, "PlaybackPositionTicks": 0}


def _announce(store, monkeypatch, native_id, playcount):
    """Kodi's VideoLibrary.OnUpdate for the row, handled by the service's
    worker against this catalogue."""
    from kofin.service.kodiuserdata import UPDATE_PLAYCOUNT, KodiUserData
    from kofin.sync.backends.api import identity

    monkeypatch.setattr(identity, "current_store", lambda: store)
    KodiUserData(None)._apply(UPDATE_PLAYCOUNT, native_id, "movie", playcount)


def test_a_late_echo_of_the_passs_own_write_is_no_viewer_edit(
    store, backend, kodi, monkeypatch
):
    """The server unmarks a movie and marks it again before the service has
    handled Kodi's announcement of the pass writing the unmark: the play
    count announced is the pass's own, and the server keeps its mark."""
    store.publish([movie(UserData=PLAYED)], library=LIB)
    backend.reconcile()
    native_id = store.mapping("a").kodi_id
    store.publish([movie(UserData=UNPLAYED)])
    backend.reconcile()
    assert kodi.rows["Movie"][native_id]["playcount"] == 0
    store.publish([movie(UserData=PLAYED)])

    _announce(store, monkeypatch, native_id, 0)
    backend.reconcile()
    assert store.local_pending() == []
    assert kodi.rows["Movie"][native_id]["playcount"] == 2


def test_a_write_whose_acknowledgement_was_lost_is_no_viewer_edit(
    store, backend, kodi, monkeypatch
):
    """A pass stopped between its setters and its commit leaves Kodi's row
    ahead of the acknowledgement: the row holds what the pass sent, and the
    server marking the movie again does not make it the viewer's unmark."""
    store.publish([movie(UserData=PLAYED)], library=LIB)
    backend.reconcile()
    native_id = store.mapping("a").kodi_id
    store.publish([movie(UserData=UNPLAYED)])
    remember_many = store.remember_many
    monkeypatch.setattr(store, "remember_many", lambda rows: 0)
    backend.reconcile()
    monkeypatch.setattr(store, "remember_many", remember_many)
    assert kodi.rows["Movie"][native_id]["playcount"] == 0
    assert store.mapping("a").applied["userdata"]["playcount"] == 2

    store.publish([movie(UserData=PLAYED)])
    backend.reconcile()
    assert store.local_pending() == []
    assert kodi.rows["Movie"][native_id]["playcount"] == 2


def test_a_viewers_unmark_in_kodi_reaches_the_outbox(store, backend, kodi, monkeypatch):
    store.publish([movie(UserData=PLAYED)], library=LIB)
    backend.reconcile()
    native_id = store.mapping("a").kodi_id
    kodi.rows["Movie"][native_id]["playcount"] = 0

    _announce(store, monkeypatch, native_id, 0)
    backend.reconcile()
    assert store.local_pending() == [("a", {"playcount": 0})]
    assert kodi.rows["Movie"][native_id]["playcount"] == 0


def test_a_viewers_unmark_and_quick_mark_again_both_reach_the_outbox(
    store, backend, kodi, monkeypatch
):
    """The mark goes back on in Kodi once the unmark has reached the server,
    before any pass has written the server's state: the row is back where
    kofin last wrote it, and the mark is still the viewer's."""
    store.publish([movie(UserData=PLAYED)], library=LIB)
    backend.reconcile()
    native_id = store.mapping("a").kodi_id
    kodi.rows["Movie"][native_id]["playcount"] = 0
    _announce(store, monkeypatch, native_id, 0)
    backend.reconcile()
    assert store.local_pending() == [("a", {"playcount": 0})]
    # Delivered: the server's answer comes back, and the outbox lets go.
    store.local_done("a", {"playcount": 0})
    store.publish([movie(UserData=UNPLAYED)])

    kodi.rows["Movie"][native_id]["playcount"] = 1
    _announce(store, monkeypatch, native_id, 1)
    backend.reconcile()
    assert store.local_pending() == [("a", {"playcount": 1})]
    assert kodi.rows["Movie"][native_id]["playcount"] == 1


FRESH = {"Played": False, "PlaybackPositionTicks": 0}


def test_a_viewers_mark_during_a_pass_outlives_its_commit(
    store, backend, kodi, monkeypatch
):
    """The viewer marks the movie after the pass read its row and before
    the pass committed: the commit acknowledges what the pass saw, and the
    mark is still queued for the server."""
    store.publish([movie(UserData=FRESH)], library=LIB)
    backend.reconcile()
    native_id = store.mapping("a").kodi_id
    store.publish([movie(UserData=FRESH, Overview="Edited")])
    remember_many = store.remember_many

    def viewer_marks_first(rows):
        kodi.rows["Movie"][native_id]["playcount"] = 1
        _announce(store, monkeypatch, native_id, 1)
        return remember_many(rows)

    monkeypatch.setattr(store, "remember_many", viewer_marks_first)
    backend.reconcile()
    monkeypatch.setattr(store, "remember_many", remember_many)
    assert store.local_pending() == [("a", {"playcount": 1})]


def test_a_viewers_unmark_after_an_unacknowledged_mark_reaches_the_outbox(
    store, backend, kodi, monkeypatch
):
    """kofin marks the movie and the pass stops before its commit; the
    viewer then unmarks it, back to the acknowledged state."""
    store.publish([movie(UserData=FRESH)], library=LIB)
    backend.reconcile()
    native_id = store.mapping("a").kodi_id
    store.publish([movie(UserData=PLAYED)])
    remember_many = store.remember_many
    monkeypatch.setattr(store, "remember_many", lambda rows: 0)
    backend.reconcile()
    monkeypatch.setattr(store, "remember_many", remember_many)
    assert kodi.rows["Movie"][native_id]["playcount"] == 2

    kodi.rows["Movie"][native_id]["playcount"] = 0
    backend.reconcile()
    assert store.local_pending() == [("a", {"playcount": 0})]


def test_a_refused_write_leaves_no_expectation(store, backend, kodi, monkeypatch):
    """Kodi refuses the mark: the row still holds what kofin wrote before,
    and the viewer marking it later is the viewer's mark."""
    store.publish([movie(UserData=FRESH)], library=LIB)
    backend.reconcile()
    native_id = store.mapping("a").kodi_id
    store.publish([movie(UserData=PLAYED)])
    original_rpc = kodi.rpc

    def refuse(method, params=None):
        if method == "VideoLibrary.SetMovieDetails":
            raise RuntimeError("refused")
        return original_rpc(method, params)

    monkeypatch.setattr(kodi, "rpc", refuse)
    try:
        backend.reconcile()
    except Exception:
        pass
    monkeypatch.setattr(kodi, "rpc", original_rpc)
    assert store.written_userdata("a")["playcount"] == 0

    store.publish([movie(UserData=FRESH)])
    kodi.rows["Movie"][native_id]["playcount"] = 1
    _announce(store, monkeypatch, native_id, 1)
    assert store.local_pending() == [("a", {"playcount": 1})]


def test_a_reset_resume_keeps_the_play_count_kofin_wrote(
    store, backend, kodi, monkeypatch
):
    """The expectation is the only record of a mark whose acknowledgement
    was lost; the viewer resetting the resume point leaves it standing."""
    store.publish([movie(UserData=FRESH)], library=LIB)
    backend.reconcile()
    store.publish([movie(UserData=PLAYED)])
    remember_many = store.remember_many
    monkeypatch.setattr(store, "remember_many", lambda rows: 0)
    backend.reconcile()
    monkeypatch.setattr(store, "remember_many", remember_many)

    store.local("a", {"position": 0.0})
    assert store.written_userdata("a")["playcount"] == 2
    store.local("a", {"playcount": 0})
    assert store.written_userdata("a")["playcount"] == 0


def test_a_write_the_batch_never_sent_is_no_viewer_edit(
    store, backend, kodi, monkeypatch
):
    """Kodi stops inside the setter batch, after the pass wrote the batch's
    expectations: the row Kodi never wrote still holds what was there, and
    the next pass writes the server's state instead of sending that back."""
    from kofin.core import kodirpc

    store.publish([movie(UserData=FRESH)], library=LIB)
    backend.reconcile()
    native_id = store.mapping("a").kodi_id
    store.publish([movie(UserData=PLAYED)])
    batch = kodirpc.batch

    def stopped(requests):
        if any(method == "VideoLibrary.SetMovieDetails" for method, _ in requests):
            raise InterruptedError("Kodi stopped")
        return batch(requests)

    monkeypatch.setattr(kodirpc, "batch", stopped)
    with pytest.raises(InterruptedError):
        backend.reconcile()
    monkeypatch.setattr(kodirpc, "batch", batch)
    assert kodi.rows["Movie"][native_id]["playcount"] == 0

    backend.reconcile()
    assert store.local_pending() == []
    assert kodi.rows["Movie"][native_id]["playcount"] == 2


def test_a_lost_acknowledgement_of_a_play_count_is_written_back(
    store, backend, kodi, monkeypatch
):
    """The pass writes a higher count and stops before its commit; the server
    goes back to the acknowledged payload. Both counts are watched, and the
    row is still written back to the server's."""
    once = {"Played": True, "PlayCount": 1, "PlaybackPositionTicks": 0}
    thrice = {"Played": True, "PlayCount": 3, "PlaybackPositionTicks": 0}
    store.publish([movie(UserData=once)], library=LIB)
    backend.reconcile()
    native_id = store.mapping("a").kodi_id
    store.publish([movie(UserData=thrice)])
    remember_many = store.remember_many
    monkeypatch.setattr(store, "remember_many", lambda rows: 0)
    backend.reconcile()
    monkeypatch.setattr(store, "remember_many", remember_many)
    assert kodi.rows["Movie"][native_id]["playcount"] == 3

    store.publish([movie(UserData=once)])
    backend.reconcile()
    assert store.local_pending() == []
    assert kodi.rows["Movie"][native_id]["playcount"] == 1


def test_snapshot_pin_survives_interrupted_scan(store, backend, kodi, monkeypatch):
    store.publish([movie()], library=LIB)
    scan = backend.scan

    def interrupted(directories, **_):
        backend._async_pending = True
        raise InterruptedError("restart")

    monkeypatch.setattr(backend, "scan", interrupted)
    with pytest.raises(InterruptedError):
        backend.reconcile()
    store.publish([movie(Overview="Later generation"), movie("b")], library=LIB)
    # The pinned membership is what the interrupted scan was listing; the
    # payload it serves is the newest, so no stale generation is applied.
    assert set(store.records()) == {"a"}
    assert set(store.records(pinned=False)) == {"a", "b"}
    monkeypatch.setattr(backend, "scan", scan)
    backend.reconcile()
    assert store.state("a").applied == 2
    # The pass that resumed the pinned listing does not add to it; the
    # next one, unpinned, imports the newcomer.
    assert store.state("b").applied == 0
    backend.reconcile()
    assert store.state("b").applied == 1
    assert len(kodi.rows["Movie"]) == 2


@pytest.mark.parametrize("finishes", [True, False])
def test_scan_wait_outlasts_a_long_scan_but_not_an_idle_one(
    store, backend, kodi, monkeypatch, finishes
):
    clock = [0.0]
    scanning = [False]
    remaining = [0]
    monkeypatch.setattr(native.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(native.xbmc, "getCondVisibility", lambda _: scanning[0])
    original_rpc = kodi.rpc

    def slow_scan(method, params=None):
        if method == "VideoLibrary.Scan":
            scanning[0], remaining[0] = True, 10
            return "OK"
        return original_rpc(method, params)

    def tick(_):
        clock[0] += 30
        if scanning[0]:
            remaining[0] -= 1
            if not remaining[0]:
                scanning[0] = False
                if finishes:
                    original_rpc(
                        "VideoLibrary.Scan",
                        {
                            "directory": paths.library_dir(
                                store.namespace, LIB, "movies"
                            )
                        },
                    )
        return False

    monkeypatch.setattr(native, "rpc", slow_scan)
    backend.monitor.waitForAbort = tick
    store.publish([movie()], library=LIB)
    directory = paths.library_dir(store.namespace, LIB, "movies")
    if finishes:
        backend.scan([directory])
        assert clock[0] >= 300
        assert len(kodi.rows["Movie"]) == 1
    else:
        with pytest.raises(TimeoutError):
            backend.scan([directory])
        assert 300 + 60 <= clock[0] <= 300 + 60 + 30


def test_acknowledgements_and_expectations_are_written_in_batches(
    store, backend, kodi, monkeypatch
):
    opens = []
    original = private.Database.__enter__

    def counting(self):
        opens.append(1)
        return original(self)

    monkeypatch.setattr(private.Database, "__enter__", counting)
    store.publish([movie("m%03d" % i) for i in range(120)], library=LIB)
    opens.clear()
    backend.reconcile()
    assert not store.pending()
    # Well under one open per item: the pass reads the catalogue a few
    # times and commits acknowledgements by the batch.
    assert len(opens) < 40


def test_whole_library_clear_survives_a_movie_that_never_imported(store, backend, kodi):
    """A member with no native row (never scanned, never acknowledged) must not
    wedge the removal of its library."""
    store.publish([movie(), movie("b"), boxset("box", "Pair", ["a", "b"])], library=LIB)
    backend.reconcile()
    store.publish([movie("c")], library=LIB)
    # "c" is published but the library is deselected before any pass imports it.
    store.publish([], library=LIB)
    kodi.calls.clear()
    backend.reconcile()
    assert not store.pending()
    assert kodi.rows["Movie"] == {}
    assert [p["clearmode"] for p in methods(kodi, "VideoLibrary.SetSourceContent")] == [
        "remove"
    ]
    # No clean for the set the library emptied: the removal takes it.
    assert not methods(kodi, "VideoLibrary.Clean")


def test_a_set_a_removed_library_emptied_goes_with_it(store, backend, kodi):
    """Kodi's clean asks the add-on about every bound folder of every
    library, whatever directory it is given, so a removal never cleans:
    the one remove deletes the set it emptied (kontell/xbmc #3), and a set
    of a library that stays is left alone."""
    store.publish([movie(), movie("b"), boxset("box", "Pair", ["a", "b"])], library=LIB)
    store.publish([movie("c"), boxset("box2", "Solo", ["c"])], library=LIB2)
    backend.reconcile()
    assert sorted(r["title"] for r in kodi.rows["BoxSet"].values()) == ["Pair", "Solo"]
    kodi.calls.clear()

    store.publish([], library=LIB)
    backend.reconcile()

    assert not methods(kodi, "VideoLibrary.Clean")
    assert not methods(kodi, "VideoLibrary.RemoveMovieSet")
    assert set(kodi.owned("Movie")) == {"c"}
    assert [r["title"] for r in kodi.rows["BoxSet"].values()] == ["Solo"]


def test_a_collection_removed_under_a_pin_an_earlier_pass_kept_leaves(
    store, backend, kodi
):
    """A pass that ends while Kodi still scans keeps its pin, and the next
    pass reads the catalogue there, where a collection removed since is
    still a member: its movies let go of the set all the same."""
    store.publish(
        [movie(), movie("b"), boxset("box", "Trilogy", ["a", "b"])], library=LIB
    )
    backend.reconcile()
    assert kodi.owned("Movie")["a"]["set"] == "Trilogy"
    store.pin()
    store.publish([], removed=["box"])
    backend.reconcile()
    assert [kodi.owned("Movie")[i]["set"] for i in ("a", "b")] == ["", ""]
    assert not kodi.rows["BoxSet"]
    assert not store.pending()


def test_episodes_of_a_show_whose_removal_fails_stay_pending(store, backend, kodi):
    store.publish(
        show_bundle(episodes=2) + show_bundle(SHOW2, episodes=1, prefix="f"),
        library=LIB,
    )
    backend.reconcile()
    store.publish([], removed=[SHOW2, "fb21", SHOW2[:4] + "s1"])
    kodi.fail = "VideoLibrary.RemoveTVShow"
    with pytest.raises(RuntimeError):
        backend.reconcile()
    # Nothing is acknowledged on the strength of a call that did not happen.
    assert {i.item_id for i, _, _ in store.pending()} == {
        SHOW2,
        "fb21",
        SHOW2[:4] + "s1",
    }
    assert "fb21" in kodi.owned("Episode")
    kodi.fail = ""
    kodi.accept_without_apply = True
    with pytest.raises(RuntimeError, match="removal not confirmed"):
        backend.reconcile()
    assert {i.item_id for i, _, _ in store.pending()} == {
        SHOW2,
        "fb21",
        SHOW2[:4] + "s1",
    }
    kodi.accept_without_apply = False
    backend.reconcile()
    assert not store.pending()
    assert set(kodi.owned("Series")) == {SHOW}


def test_collections_without_a_kodi_set_apply_without_a_row(store, backend, kodi):
    # "outside": its movies are in no selected library. "loser": the movie
    # belongs to two collections and Kodi can hold one set.
    store.publish(
        [
            movie(),
            boxset("outside", "Elsewhere", ["x", "y"]),
            boxset("winner", "Alpha", ["a"]),
            boxset("loser", "Zeta", ["a"]),
        ],
        library=LIB,
    )
    backend.reconcile()
    assert not store.pending()
    assert store.mapping("outside").kodi_id is None
    assert store.mapping("loser").kodi_id is None
    assert store.mapping("winner").kodi_id is not None
    assert kodi.owned("Movie")["a"]["set"] == "Alpha"
    # A set a synced movie should have filed, whose row is missing, is a retry.
    kodi.rows["BoxSet"].clear()
    store.publish([boxset("winner", "Alpha", ["a"], Overview="edited")])
    with pytest.raises(RuntimeError, match="no native row yet"):
        backend.reconcile()


def test_the_collection_a_movie_did_not_take_is_edited_alone(store, backend, kodi):
    """A movie in two collections files the one it took. The other,
    edited while no movie is in the pass, still has no row, and is
    acknowledged without one."""
    store.publish(
        [
            movie(),
            boxset("winner", "Alpha", ["a"]),
            boxset("loser", "Zeta", ["a"]),
        ],
        library=LIB,
    )
    backend.reconcile()
    assert store.mapping("loser").kodi_id is None
    kodi.calls.clear()
    store.publish([boxset("loser", "Zeta", ["a"], Overview="edited")])
    backend.reconcile()
    assert not store.pending()
    assert store.mapping("loser").kodi_id is None
    assert not methods(kodi, "VideoLibrary.SetMovieSetDetails")
    assert kodi.owned("Movie")["a"]["set"] == "Alpha"


def _reimported_pair(store, backend, kodi):
    """A library with one collection, imported, removed and published again;
    returns the set's row as the first import left it."""
    items = [
        movie(),
        movie("b"),
        boxset(
            "box",
            "Pair",
            ["a", "b"],
            Overview="Two films",
            ImageTags={"Primary": "p"},
        ),
    ]
    store.publish(items, library=LIB)
    backend.reconcile()
    before = copy.deepcopy(next(iter(kodi.rows["BoxSet"].values())))
    assert before["plot"] == "Two films" and before["art"]
    store.publish([], library=LIB)
    backend.reconcile()
    # A collection is not of the library, and stays applied without it.
    assert store.state("box").status == "applied"
    # The removal took the set it emptied (kontell/xbmc #3).
    assert not kodi.rows["BoxSet"]
    # Selected again: listed by name, the collection exactly as it was.
    store.publish(items, library=LIB)
    return before


def test_a_library_imported_again_gets_its_sets_details_again(store, backend, kodi):
    """A set is Kodi's to make and to drop. It goes with the last movie that
    names it and a scan makes it again from the movie's set name alone,
    under the number it had, while the collection's payload has not moved:
    nothing but its movies brings it into the pass that imports them."""
    before = _reimported_pair(store, backend, kodi)
    backend.reconcile()
    assert not store.pending()
    assert list(kodi.rows["BoxSet"].values()) == [before]
    assert store.mapping("box").kodi_id == before["setid"]


def test_a_pass_stopped_after_its_movies_still_owes_their_sets(
    store, backend, kodi, monkeypatch
):
    """The collection is pending before a movie of it is acknowledged: a Kodi
    stopped between the two kinds leaves nothing else that names the set."""
    before = _reimported_pair(store, backend, kodi)
    real = kodi.rpc

    def stopped(method, params=None):
        if method == "VideoLibrary.GetMovieSets":
            raise InterruptedError("Kodi is stopping")
        return real(method, params)

    monkeypatch.setattr(kodi, "rpc", stopped)
    with pytest.raises(InterruptedError):
        backend.reconcile()
    assert store.state("a").status == "applied"
    assert store.state("box").status == "pending"
    monkeypatch.setattr(kodi, "rpc", real)
    backend.reconcile()
    assert not store.pending()
    assert list(kodi.rows["BoxSet"].values()) == [before]


def test_a_set_is_compared_however_it_was_acknowledged(store, backend, kodi):
    """An unchanged payload acknowledged against this very id is no proof of
    what the set carries: the row under that id may be a newer one."""
    store.publish(
        [movie(), boxset("box", "Solo", ["a"], Overview="One film")], library=LIB
    )
    backend.reconcile()
    row = next(iter(kodi.rows["BoxSet"].values()))
    row.update(plot="", art={})
    store.invalidate({"box"})
    backend.reconcile()
    assert not store.pending()
    assert row["plot"] == "One film"


def test_the_collection_a_movie_falls_back_to_is_planned_with_it(store, backend, kodi):
    """A movie in two collections files one set. When the collection it took
    goes, its patch makes the other's set, and that one's payload has not
    moved either."""
    store.publish(
        [
            movie(),
            boxset("winner", "Alpha", ["a"]),
            boxset("loser", "Zeta", ["a"], Overview="The other one"),
        ],
        library=LIB,
    )
    backend.reconcile()
    assert store.mapping("loser").kodi_id is None
    store.publish([], removed=["winner"])
    backend.reconcile()
    assert not store.pending()
    assert kodi.owned("Movie")["a"]["set"] == "Zeta"
    sets = {r["title"]: r for r in kodi.rows["BoxSet"].values()}
    assert sets["Zeta"]["plot"] == "The other one"
    assert store.mapping("loser").kodi_id == sets["Zeta"]["setid"]


def test_a_collection_of_the_same_title_is_planned_with_it(store, backend, kodi):
    """Kodi holds one set of the title, and the lowest id owns it. A movie
    of the other brings that owner into the pass. The other is acknowledged
    with no row, so its plot is not written over the set."""
    store.publish(
        [
            movie(),
            movie("b"),
            boxset("one", "Dune", ["a"], Overview="From the first"),
            boxset("two", "Dune", ["b"], Overview="From the second"),
        ],
        library=LIB,
    )
    backend.reconcile()
    assert not store.pending()
    row = next(iter(kodi.rows["BoxSet"].values()))
    assert row["plot"] == "From the first"
    assert store.mapping("one").kodi_id == row["setid"]
    assert store.mapping("two").kodi_id == row["setid"]
    row["plot"] = "From the second"
    kodi.calls.clear()
    store.publish([movie("b", Overview="Edited")])
    backend.reconcile()
    assert not store.pending()
    assert [
        p.get("plot") for p in methods(kodi, "VideoLibrary.SetMovieSetDetails")
    ] == ["From the first"]
    assert row["plot"] == "From the first"
    assert store.mapping("two").kodi_id == row["setid"]


def test_only_a_movie_filed_under_a_collection_brings_it_into_the_pass(
    store, backend, kodi
):
    store.publish(
        [movie(), movie("b"), boxset("box", "Solo", ["a"], Overview="One film")],
        library=LIB,
    )
    backend.reconcile()
    kodi.calls.clear()
    store.publish([movie("b", Overview="Edited")])
    backend.reconcile()
    assert not methods(kodi, "VideoLibrary.GetMovieSets")
    store.publish([movie("a", Overview="Edited")])
    backend.reconcile()
    assert not store.pending()
    # Compared, found as it was left, and sent nothing.
    assert methods(kodi, "VideoLibrary.GetMovieSets")
    assert not methods(kodi, "VideoLibrary.SetMovieSetDetails")


def test_a_set_a_patch_made_after_a_library_was_cleared_is_found(store, backend, kodi):
    """The clear reads the set listing to see what it emptied. A movie
    patched later in the same pass makes a set that listing never saw."""
    store.publish([movie(), boxset("box", "Solo", ["a"])], library=LIB)
    store.publish(
        [
            movie("c"),
            boxset("winner", "Alpha", ["c"]),
            boxset("loser", "Zeta", ["c"], Overview="The other one"),
        ],
        library=LIB2,
    )
    backend.reconcile()
    store.publish([], library=LIB)
    store.publish([], removed=["winner"])
    backend.reconcile()
    assert not store.pending()
    sets = {r["title"]: r for r in kodi.rows["BoxSet"].values()}
    assert sets["Zeta"]["plot"] == "The other one"


def test_removing_a_collection_unfiles_its_movies_and_drops_the_empty_set(
    store, backend, kodi
):
    store.publish([movie(), movie("b"), boxset("box", "Pair", ["a", "b"])], library=LIB)
    backend.reconcile()
    assert kodi.owned("Movie")["a"]["set"] == "Pair"
    setid = store.mapping("box").kodi_id
    kodi.calls.clear()
    store.publish([], removed=["box"])
    # The coordinator invalidates the members on the removal path; the pass
    # does it again from the tombstone, so a direct removal is covered too.
    backend.reconcile()
    assert not store.pending()
    assert kodi.owned("Movie")["a"]["set"] == ""
    assert kodi.owned("Movie")["b"]["set"] == ""
    assert kodi.rows["BoxSet"] == {}
    assert len(methods(kodi, "VideoLibrary.SetMovieDetails")) == 2
    # The empty row goes by its id, and no clean asks the add-on about
    # every bound folder for it.
    assert methods(kodi, "VideoLibrary.RemoveMovieSet") == [{"setid": setid}]
    assert not methods(kodi, "VideoLibrary.Clean")
    assert store.state("box").status == "applied"


def test_a_set_id_kodi_gave_another_set_is_left_alone(store, backend, kodi):
    """Kodi numbers a new set from the highest one left, so the id a removed
    collection was acknowledged under may name another set by then. An
    emptied set cannot be read back, so what is checked is that no set with
    movies holds the id: a set someone's movie files is never removed."""
    store.publish([movie(), boxset("box", "Pair", ["a"])], library=LIB)
    store.publish([movie("c")], library=LIB2)
    backend.reconcile()
    setid = store.mapping("box").kodi_id
    kodi.rows["BoxSet"][setid]["title"] = "Someone else's"
    kodi.owned("Movie")["c"]["set"] = "Someone else's"
    store.publish([], removed=["box"])
    backend.reconcile()
    assert not store.pending()
    assert not methods(kodi, "VideoLibrary.RemoveMovieSet")
    assert kodi.rows["BoxSet"][setid]["title"] == "Someone else's"


def test_a_set_kodi_could_not_be_asked_to_remove_stays_pending(
    store, backend, kodi, monkeypatch
):
    """A Kodi that could not be asked is no proof the set is gone: the
    collection stays pending, and the next pass removes the set."""
    from kofin.core import kodirpc
    from kofin.sync.backends.api import removal

    store.publish([movie(), boxset("box", "Pair", ["a"])], library=LIB)
    backend.reconcile()
    setid = store.mapping("box").kodi_id
    store.publish([], removed=["box"])
    real = removal.kodirpc.call

    def unreachable(method, params=None):
        if method == "VideoLibrary.RemoveMovieSet":
            return kodirpc.FAILED
        return real(method, params)

    monkeypatch.setattr(removal.kodirpc, "call", unreachable)
    with pytest.raises(RuntimeError):
        backend.reconcile()
    assert store.state("box").status == "pending"
    assert setid in kodi.rows["BoxSet"]
    monkeypatch.setattr(removal.kodirpc, "call", real)
    backend.reconcile()
    assert not store.pending()
    assert setid not in kodi.rows["BoxSet"]


def test_a_collection_removed_by_id_alone_still_leaves(store, backend, kodi):
    """A removal the server reported by id carries no name (store.tombstone
    of an item never stored); the empty set still goes by the id it was
    acknowledged under."""
    store.publish([movie(), movie("b"), boxset("box", "Pair", ["a", "b"])], library=LIB)
    backend.reconcile()
    setid = store.mapping("box").kodi_id
    with private.Database() as db:
        db.cursor.execute(
            "UPDATE api_item SET payload=? WHERE item_id='box'",
            ('{"Id": "box", "Type": "BoxSet"}',),
        )
    store.publish([], removed=["box"])
    store.invalidate({"a", "b"})
    backend.reconcile()
    assert not store.pending()
    assert kodi.owned("Movie")["a"]["set"] == ""
    assert methods(kodi, "VideoLibrary.RemoveMovieSet") == [{"setid": setid}]
    assert kodi.rows["BoxSet"] == {}


def test_a_collection_removal_waits_while_a_member_still_files_it(store, backend, kodi):
    store.publish([movie(), boxset("box", "Pair", ["a"])], library=LIB)
    backend.reconcile()
    store.publish([], removed=["box"])
    kodi.fail = "VideoLibrary.SetMovieDetails"
    with pytest.raises(RuntimeError):
        backend.reconcile()
    assert store.state("box").status == "pending"
    assert store.state("box").error.startswith("RuntimeError: collection still has")
    assert kodi.rows["BoxSet"] != {}
    assert not methods(kodi, "VideoLibrary.Clean")
    kodi.fail = ""
    backend.reconcile()
    assert not store.pending()
    assert kodi.rows["BoxSet"] == {}


def test_a_movie_refresh_is_confirmed_by_its_folder_at_most_once_a_second(
    store, backend, kodi, monkeypatch
):
    """A refresh is confirmed by polling the movie's folder, not by listing
    the library."""
    from kofin.sync.backends.api import patch

    clock = [0.0]
    monkeypatch.setattr(patch.time, "monotonic", lambda: clock[0])
    original_rpc = kodi.rpc
    lists = []

    def slow_refresh(method, params=None):
        if method == "VideoLibrary.GetMovies":
            lists.append((clock[0], params["filter"]["value"]))
        if method == "VideoLibrary.RefreshMovie":
            # Kodi takes three seconds to re-create the row.
            kodi.pending_refresh = (params["movieid"], clock[0] + 3.0)
            return "OK"
        due = getattr(kodi, "pending_refresh", None)
        if due and clock[0] >= due[1]:
            kodi.pending_refresh = None
            original_rpc("VideoLibrary.RefreshMovie", {"movieid": due[0]})
        return original_rpc(method, params)

    def tick(_):
        clock[0] += 0.1
        return False

    kodi.rpc = slow_refresh
    backend.monitor.waitForAbort = tick
    store.publish([movie(), movie("b")], library=LIB)
    backend.reconcile()
    lists.clear()
    store.publish([movie(People=[{"Name": "Recast", "Type": "Actor"}])])
    backend.reconcile()
    assert not store.pending()
    folder = paths.movie_dir(store.namespace, LIB, "a")
    # The plan reads the movie's folder, and so does every poll: thirty
    # polls of 100 ms, read a handful of times, not thirty.
    reads = [value for _, value in lists]
    assert reads and set(reads) == {folder}
    assert len(reads) <= 7
    assert store.mapping("a").kodi_id in kodi.rows["Movie"]


def test_a_movie_refiled_under_its_old_id_is_compared_as_refiled(
    store, backend, kodi, monkeypatch
):
    """Kodi deletes a refreshed movie and files it again, and SQLite hands
    the highest id back out: a movie that held it is refiled under the same
    id. The full row the plan prefetched is the one before the refresh."""
    store.publish([movie(), movie("b")], library=LIB)
    backend.reconcile()
    original = kodi._refresh

    def in_place(kind, kodi_id, episodes=False):
        original(kind, kodi_id, episodes)
        row = kodi.rows[kind].pop(max(kodi.rows[kind]))
        row["movieid"] = kodi_id
        kodi.rows[kind][kodi_id] = row

    monkeypatch.setattr(kodi, "_refresh", in_place)
    ids = {i: store.mapping(i).kodi_id for i in ("a", "b")}
    recast = [{"Name": "Recast", "Type": "Actor"}]
    store.publish([movie(People=recast), movie("b", People=recast)])
    kodi.calls.clear()
    backend.reconcile()
    assert not store.pending()
    assert {i: store.mapping(i).kodi_id for i in ("a", "b")} == ids
    assert len(methods(kodi, "VideoLibrary.RefreshMovie")) == 2
    # Each refiled row was read again and matched: nothing to patch.
    assert not methods(kodi, "VideoLibrary.SetMovieDetails")


def test_a_movie_folder_read_keeps_the_version_rows_kodi_filed_apart(
    store, backend, kodi
):
    store.publish([movie()], library=LIB)
    backend.reconcile()
    own = store.mapping("a").kodi_id
    apart = max(kodi.rows["Movie"]) + 1
    kodi.rows["Movie"][apart] = dict(
        copy.deepcopy(kodi.rows["Movie"][own]),
        movieid=apart,
        file=paths.version_url(store.namespace, LIB, "a", "s2"),
    )
    readback = backend.readback
    readback.clear()
    assert [r["movieid"] for r in readback.version_rows(LIB, "a")] == [apart]
    row, versions = readback.item("Movie", LIB, "a")
    assert row["movieid"] == own
    assert [r["movieid"] for r in versions] == [apart]
    # Grouped by the user later: the cached scope loses the row with the read.
    del kodi.rows["Movie"][apart]
    row, versions = readback.item("Movie", LIB, "a")
    readback.refreshed("Movie", LIB, "", "a", own, row, versions)
    assert readback.version_rows(LIB, "a") == []
    assert readback.scope("Movie", LIB)["a"]["movieid"] == own


def test_a_version_file_is_removed_with_its_movie(store, backend, kodi):
    """A version Kodi filed as its own movie is found under the movie's
    folder, the first source's version URL included: that source is the
    movie's file now, and the URL can still be a row of its own. One
    listing of the folder finds them; the library is not listed and the
    add-on is not asked about any file."""
    store.publish(
        [
            movie(
                MediaSources=[
                    {"Id": "s1", "Name": "Director's Cut", "Container": "mkv"},
                    {"Id": "s2", "Name": "Theatrical Cut", "Container": "mkv"},
                ]
            ),
            # The other movie stays, so this removal is not a library clear.
            movie("b"),
        ],
        library=LIB,
    )
    backend.reconcile()
    own = store.mapping("a").kodi_id
    first = paths.version_url(store.namespace, LIB, "a", "s1")
    second = paths.version_url(store.namespace, LIB, "a", "s2")
    apart = max(kodi.rows["Movie"]) + 1
    earlier = apart + 1
    kodi.rows["Movie"][apart] = dict(
        copy.deepcopy(kodi.rows["Movie"][own]),
        movieid=apart,
        file=second,
    )
    kodi.rows["Movie"][earlier] = dict(
        copy.deepcopy(kodi.rows["Movie"][own]),
        movieid=earlier,
        file=first,
    )
    kodi.calls.clear()
    store.publish([], removed=["a"])
    backend.reconcile()
    assert not methods(kodi, "Files.GetFileDetails")
    assert folder_listings(kodi) == [paths.movie_dir(store.namespace, LIB, "a")]
    assert {p["movieid"] for p in methods(kodi, "VideoLibrary.RemoveMovie")} == {
        own,
        apart,
        earlier,
    }
    assert own not in kodi.rows["Movie"]
    assert apart not in kodi.rows["Movie"] and earlier not in kodi.rows["Movie"]
    assert set(kodi.owned("Movie")) == {"b"}
    assert not store.pending()


def test_a_version_file_grouped_under_another_movie_is_left_there(store, backend, kodi):
    """A version grouped under another movie is that movie's row, filed
    under its own folder, and is not removed."""
    store.publish(
        [
            movie(
                MediaSources=[
                    {"Id": "s1", "Name": "Director's Cut", "Container": "mkv"},
                    {"Id": "s2", "Name": "Theatrical Cut", "Container": "mkv"},
                ]
            ),
            movie("b"),
        ],
        library=LIB,
    )
    backend.reconcile()
    own = store.mapping("a").kodi_id
    other = store.mapping("b").kodi_id
    version = paths.version_url(store.namespace, LIB, "a", "s2")
    kodi.rows["Movie"][other]["versions"] = [version]
    kodi.calls.clear()
    store.publish([], removed=["a"])
    backend.reconcile()
    assert other in kodi.rows["Movie"]
    assert {"movieid": other} not in methods(kodi, "VideoLibrary.RemoveMovie")
    assert {"movieid": own} in methods(kodi, "VideoLibrary.RemoveMovie")
    assert folder_listings(kodi) == [paths.movie_dir(store.namespace, LIB, "a")]
    assert set(kodi.owned("Movie")) == {"b"}
    assert not store.pending()


def test_a_tombstone_whose_row_kodi_already_deleted_is_forgotten(store, backend, kodi):
    """A stored id Kodi has dropped, or given to another row, is read and
    then left alone. Neither keeps the removal pending, and the foreign
    row is not removed."""
    store.publish([movie(), movie("b"), movie("c")], library=LIB)
    backend.reconcile()
    gone = store.mapping("a").kodi_id
    reissued = store.mapping("b").kodi_id
    store.publish([], removed=["a", "b"])
    del kodi.rows["Movie"][gone]
    kodi.rows["Movie"][reissued] = {
        "movieid": reissued,
        "file": "/foreign/other.mkv",
        "uniqueid": {"imdb": "foreign"},
        "set": "",
    }
    kodi.calls.clear()
    backend.reconcile()
    assert not store.pending()
    assert not methods(kodi, "VideoLibrary.RemoveMovie")
    assert methods(kodi, "VideoLibrary.GetMovieDetails")
    assert reissued in kodi.rows["Movie"]
    assert set(kodi.owned("Movie")) == {"c"}


def test_a_vanished_show_takes_its_pending_episodes_with_it(store, backend, kodi):
    store.publish(
        show_bundle(episodes=3) + show_bundle(SHOW2, episodes=1, prefix="f"),
        library=LIB,
    )
    backend.reconcile()
    store.publish([], removed=[SHOW, "ea11", "ea12", "ea13", SHOW[:4] + "s1"])
    # Kodi already dropped the show and, with it, every episode row.
    kodi._remove_show(store.mapping(SHOW).kodi_id)
    kodi.calls.clear()
    backend.reconcile()
    assert not store.pending()
    assert not methods(kodi, "VideoLibrary.RemoveTVShow")
    assert not methods(kodi, "VideoLibrary.RemoveEpisode")
    assert set(kodi.owned("Series")) == {SHOW2}
    assert set(kodi.owned("Episode")) == {"fb21"}


def test_scans_are_issued_one_at_a_time(store, backend, kodi, monkeypatch):
    """Kodi's UpdateLibrary builtin, which VideoLibrary.Scan and
    AudioLibrary.Scan both go through, stops a running scan instead of
    queuing a second one, so each scan waits for the one before."""
    from kofin.sync.backends.api import native as native_module

    issued = []
    scanning = {"on": False}
    original = kodi.rpc

    def rpc(method, params=None):
        if method == "VideoLibrary.Scan":
            assert not scanning["on"], "a scan was issued while another was running"
            issued.append(params["directory"])
            scanning["on"] = True
            return "OK"
        return original(method, params)

    polls = {"n": 0}

    def visible(flag):
        if flag == "Library.IsScanningVideo" and scanning["on"]:
            # The scan "finishes" on the third poll.
            polls["n"] += 1
            if polls["n"] >= 3:
                polls["n"] = 0
                scanning["on"] = False
                backend.monitor.finished += 1
            return True
        return False

    monkeypatch.setattr(native_module, "rpc", rpc)
    monkeypatch.setattr(native_module.xbmc, "getCondVisibility", visible)
    backend.scan(["plugin://a/", "plugin://b/", "plugin://c/"])
    assert issued == ["plugin://a/", "plugin://b/", "plugin://c/"]
    assert backend.monitor.finished == 3


def test_a_first_import_under_repair_acknowledges_without_a_write(store, backend, kodi):
    """The pass after every complete enumeration runs as a repair; a row the
    scanner just filed from this listing has nothing stale behind it."""
    store.publish([movie()], library=LIB)
    backend.reconcile(repair=True)
    assert store.mapping("a") is not None
    assert not any(method == "VideoLibrary.SetMovieDetails" for method, _ in kodi.calls)
    # A later repair of a row whose acknowledged hash moved still writes.
    store.publish([movie(Overview="Changed")])
    kodi.rows["Movie"][store.mapping("a").kodi_id]["plot"] = "Changed"
    backend.reconcile(repair=True)
    assert any(method == "VideoLibrary.SetMovieDetails" for method, _ in kodi.calls)


def test_a_movie_scanned_by_name_is_bound_without_noupdate_for_the_scan_only(
    store, backend, kodi
):
    """Kodi's info dialog loads a movie's cast only through a scraper on the
    movie's own folder, so every folder is bound; noupdate keeps Update
    library off them, and the scanner would skip a noupdate folder it was
    told to scan by name, so the flag is lifted for that scan alone."""
    backend.setup()
    store.publish([movie("a"), movie("b"), movie("c")], library=LIB)
    backend.reconcile()
    folders = {paths.movie_dir(store.namespace, LIB, i) for i in "abc"}
    assert folders <= set(kodi.bindings)
    assert all(kodi.noupdate[f] for f in folders)
    store.publish([movie("a"), movie("b"), movie("c"), movie("d")], library=LIB)
    backend.reconcile()
    folder = paths.movie_dir(store.namespace, LIB, "d")
    assert folder in kodi.scanned and "d" in kodi.owned("Movie")
    # The first import's scan left the root in Kodi's directory cache, where
    # it lists files and no folder: forgotten first, or the folder "does not
    # exist" and its scan is skipped.
    assert kodi.forgotten == [paths.library_dir(store.namespace, LIB, "movies")]
    assert kodi.skipped == []
    flags = [
        p.get("noupdate")
        for p in methods(kodi, "VideoLibrary.SetSourceContent")
        if p["path"] == folder and p["content"] == "movies"
    ]
    assert flags == [False, True]
    assert not store.pending()


def test_two_new_movies_scanned_by_name_forget_their_root_once(store, backend, kodi):
    """Kodi holds the root from the first import's scan; it is forgotten
    once, before the one scan of the two folders below it."""
    backend.setup()
    store.publish([movie(i) for i in "abc"], library=LIB)
    backend.reconcile()
    store.publish([movie(i) for i in "abcde"], library=LIB)
    backend.reconcile()
    folders = [paths.movie_dir(store.namespace, LIB, i) for i in "de"]
    scans = [d for d in kodi.scanned if set(paths.folders_of(d)) & set(folders)]
    assert [sorted(paths.folders_of(d)) for d in scans] == [folders]
    assert kodi.forgotten == [paths.library_dir(store.namespace, LIB, "movies")]
    assert kodi.skipped == []
    assert {"d", "e"} <= set(kodi.owned("Movie"))
    assert not store.pending()


def test_the_movie_folders_of_an_older_profile_are_bound_outside_the_pending_gate(
    store, backend, kodi, monkeypatch
):
    """A pass plans pending rows only, so the folders of rows an earlier
    build imported are bound from the catalogue: once with the flag forced
    on for every folder (the store does not record a binding's flag), then
    only the folders the store does not know, and nothing is scanned."""
    from kofin.sync.backends.api import native as native_module
    from tests.unit.fakes import FakeAddon

    FakeAddon.store = {}
    monkeypatch.setattr("xbmcaddon.Addon", FakeAddon)
    backend.setup()
    store.publish([movie("a"), movie("b")], library=LIB)
    backend.reconcile()
    a, b = (paths.movie_dir(store.namespace, LIB, i) for i in "ab")
    assert (
        FakeAddon.store[native_module.MOVIE_BINDINGS_SETTING]
        == native_module.EXTRAS_BINDINGS_STATE
    )
    # An older profile: one folder never bound, one bound without the flag.
    kodi.bindings.pop(a)
    store.unbind(a)
    kodi.noupdate[b] = False
    FakeAddon.store[native_module.MOVIE_BINDINGS_SETTING] = ""
    kodi.scanned.clear()
    kodi.calls.clear()
    backend.bind_movie_folders()
    assert kodi.bindings[a] == "movies" and kodi.noupdate[a] is True
    assert kodi.noupdate[b] is True
    assert kodi.scanned == []
    assert (
        FakeAddon.store[native_module.MOVIE_BINDINGS_SETTING]
        == native_module.EXTRAS_BINDINGS_STATE
    )
    # Done once: the next call binds nothing the store knows.
    kodi.calls.clear()
    backend.bind_movie_folders()
    assert not methods(kodi, "VideoLibrary.SetSourceContent")
    kodi.bindings.pop(b)
    store.unbind(b)
    backend.bind_movie_folders()
    assert [p["path"] for p in methods(kodi, "VideoLibrary.SetSourceContent")] == [b]


def test_the_library_binds_movie_folders_once_when_nothing_is_pending(
    store, monkeypatch
):
    from types import SimpleNamespace

    from tests.unit.apifixtures import Server, worker

    w = worker(store, Server({LIB: [movie()]}), [LIB], monkeypatch)
    calls = []
    native = SimpleNamespace(
        reconcile=lambda repair=False: calls.append("reconcile"),
        bind_movie_folders=lambda: calls.append("bind"),
        settings_owed=False,
    )
    assert not store.has_pending()
    w.apply(native)
    w.apply(native)
    assert calls == ["bind"]
    # A failure is retried after a pause, not every tick and not never.
    import time

    from kofin.sync.backends.api import library as library_module

    def failing():
        calls.append("fail")
        raise OSError("rpc away")

    w._bindings_due = 0.0
    broken = SimpleNamespace(
        reconcile=native.reconcile, bind_movie_folders=failing, settings_owed=False
    )
    w.apply(broken)
    w.apply(broken)
    assert calls == ["bind", "fail"]
    assert (
        time.monotonic()
        < w._bindings_due
        <= time.monotonic() + library_module.BINDINGS_RETRY
    )
    w._bindings_due = 0.0
    w.apply(native)
    assert calls == ["bind", "fail", "bind"] and w._bindings_due == float("inf")


def test_a_failed_scan_still_puts_noupdate_back_on_the_folders(
    store, backend, kodi, monkeypatch
):
    backend.setup()
    store.publish([movie("a"), movie("b"), movie("c")], library=LIB)
    backend.reconcile()
    store.publish([movie("a"), movie("b"), movie("c"), movie("d")], library=LIB)
    folder = paths.movie_dir(store.namespace, LIB, "d")

    def failing(*args, **kwargs):
        raise OSError("scan lost")

    monkeypatch.setattr(backend, "scan", failing)
    with pytest.raises(OSError):
        backend.reconcile()
    assert kodi.noupdate[folder] is True


def test_a_failed_lift_of_noupdate_still_restores_the_folders_bound_so_far(
    store, backend, kodi, monkeypatch
):
    """The lift before a scan by name binds a batch of folders without the
    flag; when it fails part-way the ones already lifted get it back."""
    from kofin.sync.backends.api import native as native_module

    backend.setup()
    store.publish([movie("a"), movie("b"), movie("c")], library=LIB)
    backend.reconcile()
    store.publish(
        [movie("a"), movie("b"), movie("c"), movie("d"), movie("e")], library=LIB
    )
    d, e = (paths.movie_dir(store.namespace, LIB, i) for i in "de")
    real = native_module.rpc_batch

    def failing_lift(requests):
        replies = real(requests)
        return [
            OSError("rpc away") if p["path"] == e and not p.get("noupdate") else r
            for (m, p), r in zip(requests, replies)
        ]

    monkeypatch.setattr(native_module, "rpc_batch", failing_lift)
    with pytest.raises(OSError):
        backend.reconcile()
    assert kodi.noupdate[d] is True and kodi.noupdate[e] is True
    assert kodi.scanned.count(d) == 0


def test_a_count_that_differs_only_in_size_is_not_a_viewers_edit():
    """A viewer's edit is the watched mark going on or off. Kodi and the
    server having counted differently is not one: read as one, Kodi's count
    would go up to the server after every play."""
    edits = patch.local_edits
    # Kodi counted the play it made, the server counted it too: 2 against 1.
    assert edits({"playcount": 2}, {"playcount": 1}, {"playcount": 1}) == {}
    assert edits({"playcount": 1}, {"playcount": 3}, {"playcount": 4}) == {}
    # The mark going on, and coming off.
    assert edits({"playcount": 2}, {"playcount": 0}, {"playcount": 0}) == {
        "playcount": 2
    }
    video = {"playcount": 3, "resume": {"position": 0}}
    assert edits({"playcount": 0}, {"playcount": 3}, video) == {"playcount": 0}
    # A song's mark cannot come off in Kodi: only a rebuilt row reads this way.
    assert edits({"playcount": 0}, {"playcount": 3}, {"playcount": 3}) == {}
    # The server already says what Kodi says.
    assert edits({"playcount": 1}, {"playcount": 0}, {"playcount": 5}) == {}


def test_a_count_kodi_ran_ahead_on_is_brought_back_to_the_servers(store, backend, kodi):
    store.publish(show_bundle(), library=LIB)
    backend.reconcile()
    store.publish([episode("ea11", UserData={"Played": True, "PlayCount": 1})])
    backend.reconcile()
    row = kodi.rows["Episode"][store.mapping("ea11").kodi_id]
    assert row["playcount"] == 1
    # Kodi's player counts the same play again.
    row["playcount"] = 2
    store.publish(
        [episode("ea11", UserData={"Played": True, "PlayCount": 1}, Overview="x")]
    )
    backend.reconcile()
    assert row["playcount"] == 1
    assert store.local_pending() == []
    assert not store.pending()


def scans(kodi):
    return [p["directory"] for p in methods(kodi, "VideoLibrary.Scan")]


def test_a_video_patch_kodi_does_not_announce_ends_the_pass_with_one_library_event(
    store, backend, kodi
):
    """Kodi's video setters announce a play count or a last played they
    moved and nothing else, and a home widget lists itself again on an
    announcement alone, so a pass that patched anything else ends with one
    scan of a directory that is not there, after its last setter."""
    backend.setup()
    store.publish(show_bundle(episodes=2) + [movie()], library=LIB)
    backend.reconcile()
    played = {"Played": True, "PlayCount": 1, "PlaybackPositionTicks": 120000000}
    # A play count from the server: Kodi announces it.
    kodi.calls.clear()
    store.publish([movie(UserData=played)])
    backend.reconcile()
    assert len(methods(kodi, "VideoLibrary.SetMovieDetails")) == 1
    assert scans(kodi) == []
    # A movie's plot and an episode's: two setters, one event after both.
    kodi.calls.clear()
    store.publish(
        [movie(UserData=played, Overview="Edited"), episode("ea11", Overview="Edited")]
    )
    backend.reconcile()
    called = [method for method, _ in kodi.calls]
    setters = [i for i, m in enumerate(called) if ".Set" in m and m.endswith("Details")]
    assert len(setters) == 2
    assert scans(kodi) == [native.NOWHERE]
    assert called.index("VideoLibrary.Scan") > max(setters)
    assert methods(kodi, "VideoLibrary.Scan")[0]["showdialogs"] is False
    # A pass that writes nothing announces nothing.
    kodi.calls.clear()
    store.publish([movie(UserData=played, Overview="Edited")])
    backend.reconcile()
    assert not methods(kodi, "VideoLibrary.SetMovieDetails")
    assert scans(kodi) == []
    assert not store.pending()


def test_a_withdrawn_season_name_ends_the_pass_with_one_library_event(
    store, backend, kodi
):
    """A withdrawn name is sent as an empty title that no readback can
    compare, and Kodi announces it no more than a rename: the pass that
    clears it ends with the scan of nowhere, and the passes after it have
    nothing of the name left to send."""
    backend.setup()
    store.publish(show_bundle(), library=LIB)
    backend.reconcile()
    store.publish([season(SHOW[:4] + "s1", SHOW, 1, Name="Book Uno")])
    backend.reconcile()
    kodi.calls.clear()
    store.publish([season(SHOW[:4] + "s1", SHOW, 1)])
    backend.reconcile()
    assert [p["title"] for p in methods(kodi, "VideoLibrary.SetSeasonDetails")] == [""]
    assert scans(kodi) == [native.NOWHERE]
    kodi.calls.clear()
    store.publish([season(SHOW[:4] + "s1", SHOW, 1)])
    backend.reconcile()
    assert not methods(kodi, "VideoLibrary.SetSeasonDetails")
    assert scans(kodi) == []
    assert not store.pending()


def test_a_later_stamp_of_kodis_own_is_the_same_play():
    """The server stamps a play when it starts and Kodi when it ends, so a
    later stamp of Kodi's is no difference to write back."""
    same = metadata.same_play
    assert same("2026-10-12 14:24:33", "2026-10-12 14:24:08")
    assert same("2026-10-12 14:24:08", "2026-10-12 14:24:08")
    # The server's is the later one: played somewhere else afterwards.
    assert not same("2026-10-12 14:24:08", "2026-10-12 14:24:33")
    # Later by the stop report alone: Kodi stamps the end of a song and the
    # server the stop kofin sends after it.
    assert same("2026-10-15 13:41:53", "2026-10-15 13:41:54")
    assert same("2026-10-15 13:41:44", "2026-10-15 13:41:54")
    assert not same("2026-10-15 13:41:43", "2026-10-15 13:41:54")
    # Not a sitting apart: a stamp Kodi made up on the day of an import
    # against a play of years ago.
    assert not same("2026-10-12 14:24:33", "2019-03-01 20:00:00")
    # A mark cleared, or never there.
    assert not same("2026-10-12 14:24:33", "")
    assert not same("", "2026-10-12 14:24:33")
    assert same("", "")
    assert not same("not a date", "2026-10-12 14:24:33")
    row = {"playcount": 1, "lastplayed": "2026-10-12 14:24:33"}
    assert patch.matches(row, {"playcount": 1, "lastplayed": "2026-10-12 14:24:08"})
    assert not patch.matches(row, {"playcount": 2, "lastplayed": "2026-10-12 14:24:08"})
    assert not patch.matches(row, {"playcount": 1, "lastplayed": ""})


def test_an_episode_filed_with_its_shows_poster_loses_it_at_the_next_compare(
    store, backend, kodi
):
    """Rows an earlier build filed carry the show's poster as the episode's
    own. It is a key kofin put there, so the pass that compares the row
    takes it off."""
    items = show_bundle(episodes=1)
    for item in items:
        if item["Type"] == "Episode":
            item["ImageTags"] = {"Primary": "still"}
            item["SeriesPrimaryImageTag"] = "show-poster"
    store.publish(items, library=LIB)
    backend.reconcile()
    row = kodi.rows["Episode"][store.mapping("ea11").kodi_id]
    assert "poster" not in row["art"] and row["art"]["thumb"]
    # As the earlier build left it: the poster on the row, and on record as
    # a key kofin owns.
    row["art"]["poster"] = "http://server/Items/show/Images/Primary?tag=show-poster"
    mapping = store.mapping("ea11")
    applied = dict(mapping.applied)
    applied["owned"] = dict(
        applied["owned"], art=sorted(applied["owned"]["art"] + ["poster"])
    )
    applied["inputs"] = "made by the earlier serializer"
    store.remember(
        "ea11", store.state("ea11").desired, mapping.kodi_id, applied, "Episode"
    )
    store.invalidate(["ea11"])
    backend.reconcile()
    assert "poster" not in row["art"]
    assert row["art"]["thumb"]
    assert not store.pending()


def test_a_stopped_clear_is_not_over_until_kodi_has_answered(monkeypatch):
    """The clear runs on a thread of its own so that the bar can move. A
    stop must not leave that call behind in Kodi with nobody waiting on it:
    the next service generation would issue the same clear beside it."""
    import threading
    from types import SimpleNamespace

    from kofin.sync.backends.api import removal

    answer = threading.Event()
    answered = []

    def rpc(method, params):
        answer.wait(5)
        answered.append(method)

    monkeypatch.setattr(removal, "rpc", rpc)
    monkeypatch.setattr(removal, "removing", lambda library: "Removing library")
    native = SimpleNamespace(
        key="key",
        progress=SimpleNamespace(
            phase=lambda *a: None, at=lambda *a: None, restore=lambda saved: None
        ),
        abort=lambda: True,
        monitor=SimpleNamespace(removed=0, waitForAbort=lambda seconds: True),
    )
    timer = threading.Timer(0.2, answer.set)
    timer.start()
    try:
        with pytest.raises(InterruptedError):
            removal.clear_library(native, LIB, {"Movie"})
        assert answered == ["VideoLibrary.SetSourceContent"]
    finally:
        timer.cancel()
        answer.set()


def test_a_clear_in_one_transaction_moves_the_bar_by_kodis_announcements(
    monkeypatch,
):
    """A Kodi that removes the library in one transaction lists every row
    until it commits, and announces each row as it removes it: the bar
    follows the announcements."""
    import threading
    from types import SimpleNamespace

    from kofin.sync.backends.api import removal

    committed = threading.Event()
    monitor = SimpleNamespace(removed=7)

    def rpc(method, params):
        committed.wait(5)

    def wait(seconds):
        # Two rows announced per wait; the third wait finds them all gone.
        monitor.removed += 2
        if monitor.removed - 7 >= 6:
            committed.set()
        return False

    monitor.waitForAbort = wait
    shown = []
    monkeypatch.setattr(removal, "rpc", rpc)
    monkeypatch.setattr(removal, "removing", lambda library: "Removing")
    monkeypatch.setattr(removal, "_rows", lambda kinds: 5)
    native = SimpleNamespace(
        key="key",
        progress=SimpleNamespace(
            phase=lambda *a: None,
            at=lambda done, text: shown.append(text),
            restore=lambda saved: None,
        ),
        abort=lambda: False,
        monitor=monitor,
        readback=SimpleNamespace(clear=lambda: None, scope=lambda *a: {}),
        store=SimpleNamespace(unbind=lambda root: None),
    )
    removal.clear_library(native, LIB, {"Movie"}, rows=5)
    assert shown[:2] == ["Removing 2 / 5", "Removing 4 / 5"]
    assert all(text != "Removing 0 / 5" for text in shown)


def test_a_missed_reading_leaves_the_bar_where_the_listing_put_it(monkeypatch):
    """On a Kodi whose announcements do not reach the pass, the listing is
    the bar's only count, and a reading Kodi misses changes nothing."""
    import threading
    from types import SimpleNamespace

    from kofin.sync.backends.api import removal

    committed = threading.Event()
    readings = iter([5, 4, 3, None, 2])

    def rows(kinds):
        left = next(readings)
        if left is None:
            raise RuntimeError("VideoLibrary.GetMovies: busy")
        if left == 2:
            committed.set()
        return left

    shown = []
    monkeypatch.setattr(removal, "rpc", lambda method, params: committed.wait(5))
    monkeypatch.setattr(removal, "removing", lambda library: "Removing")
    monkeypatch.setattr(removal, "_rows", rows)
    native = SimpleNamespace(
        key="key",
        progress=SimpleNamespace(
            phase=lambda *a: None,
            at=lambda done, text: shown.append(text),
            restore=lambda saved: None,
        ),
        abort=lambda: False,
        monitor=SimpleNamespace(removed=0, waitForAbort=lambda seconds: False),
        readback=SimpleNamespace(clear=lambda: None, scope=lambda *a: {}),
        store=SimpleNamespace(unbind=lambda root: None),
    )
    removal.clear_library(native, LIB, {"Movie"}, rows=5)
    assert shown[:3] == ["Removing 1 / 5", "Removing 2 / 5", "Removing 3 / 5"]


def test_the_monitor_counts_the_rows_kodi_announces_removing():
    from kofin.sync.backends.api import native

    monitor = native.Monitor()
    for kind in ("movie", "episode", "musicvideo", "tvshow", "season", "set"):
        monitor.onNotification(
            "xbmc", "VideoLibrary.OnRemove", '{"id": 1, "type": "%s"}' % kind
        )
    monitor.onNotification("xbmc", "VideoLibrary.OnUpdate", '{"type": "movie"}')
    monitor.onNotification("xbmc", "VideoLibrary.OnRemove", "not json")
    assert monitor.removed == 3


def test_a_row_count_kodi_refuses_does_not_keep_a_library_from_being_cleared(
    monkeypatch,
):
    """The count before the clear is for the bar alone."""
    from types import SimpleNamespace

    from kofin.sync.backends.api import removal

    calls = []
    monkeypatch.setattr(removal, "rpc", lambda method, params: calls.append(method))
    monkeypatch.setattr(removal, "removing", lambda library: "Removing library")

    def refused(kinds):
        raise RuntimeError("VideoLibrary.GetMovies: refused")

    monkeypatch.setattr(removal, "_rows", refused)
    native = SimpleNamespace(
        key="key",
        progress=SimpleNamespace(
            phase=lambda *a: None, at=lambda *a: None, restore=lambda saved: None
        ),
        abort=lambda: False,
        monitor=SimpleNamespace(removed=0, waitForAbort=lambda seconds: False),
        readback=SimpleNamespace(clear=lambda: None, scope=lambda *a: {}),
        store=SimpleNamespace(unbind=lambda root: calls.append("unbind")),
    )
    removal.clear_library(native, LIB, {"Movie"}, rows=5)
    assert calls == ["VideoLibrary.SetSourceContent", "unbind"]


def _movie_listings(kodi, store, library=LIB):
    """The GetMovies calls that list a library's rows: a count asks for
    none."""
    root = paths.library_dir(store.namespace, library, "movies")
    return [
        p
        for p in methods(kodi, "VideoLibrary.GetMovies")
        if p.get("properties") and (p.get("filter") or {}).get("value") == root
    ]


def test_a_small_movie_pass_reads_its_movies_by_their_folders(store, backend, kodi):
    """A pass that files, patches or removes a few movies reads each by its
    folder, and the library is counted, never listed."""
    store.publish([movie(), movie("b"), movie("c")], library=LIB)
    backend.reconcile()
    kodi.calls.clear()
    store.publish([movie("d")], membership=LIB)
    backend.reconcile()
    assert not store.pending()
    assert store.mapping("d").kodi_id in kodi.rows["Movie"]
    # Three movies of four present: scanned by its folder, not the root.
    assert kodi.scanned[-1] == paths.movie_dir(store.namespace, LIB, "d")
    assert _movie_listings(kodi, store) == []
    folders = {
        (p.get("filter") or {}).get("value")
        for p in methods(kodi, "VideoLibrary.GetMovies")
        if p.get("properties")
    }
    assert folders == {paths.movie_dir(store.namespace, LIB, "d")}
    kodi.calls.clear()
    store.publish([movie(Overview="Changed")])
    backend.reconcile()
    assert not store.pending()
    assert kodi.rows["Movie"][store.mapping("a").kodi_id]["plot"] == "Changed"
    assert _movie_listings(kodi, store) == []
    kodi.calls.clear()
    store.publish([], removed=["b"])
    backend.reconcile()
    assert not store.pending()
    assert store.mapping("b") is None
    assert len(kodi.rows["Movie"]) == 3
    assert _movie_listings(kodi, store) == []


def test_a_pass_of_many_movies_lists_the_library(store, backend, kodi):
    """From WHOLE_LIBRARY_ROWS movies on, the library is read in one
    listing, not a folder at a time."""
    from kofin.sync.backends.api.readback import Readback

    many = Readback.WHOLE_LIBRARY_ROWS
    store.publish([movie("m%02d" % n) for n in range(many)], library=LIB)
    backend.reconcile()
    kodi.calls.clear()
    store.publish([movie("m%02d" % n, Overview="Changed") for n in range(many)])
    backend.reconcile()
    assert not store.pending()
    assert _movie_listings(kodi, store)
    root = paths.library_dir(store.namespace, LIB, "movies")
    assert all(
        (p.get("filter") or {}).get("value") in (None, root)
        for p in methods(kodi, "VideoLibrary.GetMovies")
    )


def test_the_pass_names_the_item_it_has_kodi_refresh(store, backend, kodi, monkeypatch):
    """Kodi's refresh job asks the provider for the item between the call
    and the new row, and the provider passes a refresh nobody named to the
    service as a viewer's: the name is up for exactly that long."""
    from kofin.core import state
    from tests.unit.fakes import FakeWindow

    FakeWindow.store = {}
    monkeypatch.setattr("xbmcgui.Window", FakeWindow)
    store.publish(show_bundle(), library=LIB)
    backend.reconcile()
    named = []
    rpc = kodi.rpc

    def refreshing(method, params=None):
        if method == "VideoLibrary.RefreshEpisode":
            named.append(state.native_refresh())
        return rpc(method, params)

    kodi.rpc = refreshing
    store.publish([episode("ea11", People=[{"Name": "Other", "Type": "GuestStar"}])])
    backend.reconcile()
    assert named == ["ea11"]
    assert state.native_refresh() == ""

    # A refresh that is stopped takes its name down with it.
    wait = backend.wait

    def stopped(predicate, *args, **kwargs):
        if not state.native_refresh():
            return wait(predicate, *args, **kwargs)
        named.append(state.native_refresh())
        raise InterruptedError("native operation interrupted")

    monkeypatch.setattr(backend, "wait", stopped)
    store.publish([episode("ea12", People=[{"Name": "Other", "Type": "GuestStar"}])])
    with pytest.raises(InterruptedError):
        backend.reconcile()
    assert named == ["ea11", "ea12", "ea12"]
    assert state.native_refresh() == ""
