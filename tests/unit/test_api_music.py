"""Native music through the fake Kodi: import, userdata, rescans, removals."""

import pytest

from kofin.sync.backends.api import metadata, paths
from kofin.sync.backends.api.capabilities import ALL
from kofin.sync.backends.api.readback import artist_key
from tests.unit.apikodi import song_id_of
from tests.unit.apifixtures import (  # noqa: F401
    ALBUM,
    ALBUM2,
    ARTIST,
    ARTIST2,
    LIB,
    LIB2,
    SHOW,
    album,
    album_bundle,
    artist,
    backend,
    boxset,
    episode,
    kodi,
    methods,
    movie,
    show_bundle,
    song,
    store,
)


def owned_songs(kodi):
    return {song_id_of(r["file"]): r for r in kodi.songs.values()}


def test_music_import_files_songs_under_album_directories(store, backend, kodi):
    items = album_bundle(songs=3) + album_bundle(ALBUM2, ARTIST2, songs=2, prefix="u")
    items[2]["UserData"] = {
        "Played": True,
        "PlayCount": 4,
        "LastPlayedDate": "2026-07-10T19:17:42Z",
    }
    store.publish(items, library=LIB)
    backend.reconcile()
    assert not store.pending()
    # Every directory is new and one part lists them both; no binding is
    # made, the music scanner needs none.
    assert kodi.music_scanned == [paths.music_part(store.namespace, LIB, 0)]
    assert sorted(kodi.music_folders) == sorted([ALBUM, ALBUM2])
    assert not methods(kodi, "VideoLibrary.SetSourceContent")
    songs = owned_songs(kodi)
    assert set(songs) == {"tc31", "tc32", "tc33", "ud41", "ud42"}
    assert songs["tc31"]["file"] == paths.playback_url(
        store.namespace, "Audio", LIB, "tc31", ALBUM, "flac"
    )
    assert songs["tc31"]["musicbrainztrackid"] == "mb-track-tc31"
    # The scanner zeroes a new song's play count: one patch, for the one
    # played song, and none for the four that match already.
    patches = methods(kodi, "AudioLibrary.SetSongDetails")
    assert len(patches) == 1 and patches[0]["playcount"] == 4
    assert patches[0]["songid"] == songs["tc31"]["songid"]
    assert patches[0]["lastplayed"] == metadata.userdata(items[2])["lastplayed"]
    assert songs["tc31"]["playcount"] == 4
    # No details call confirms a song: the scope does, once.
    assert not methods(kodi, "AudioLibrary.GetSongDetails")
    # Albums and artists are found through the songs and patched for what
    # the scanner cannot derive: art and description.
    album_row = kodi.albums[store.mapping(ALBUM).kodi_id]
    assert album_row["art"]["thumb"].endswith(
        "/Items/%s/Images/Primary?tag=cover" % ALBUM
    )
    assert album_row["description"] == "Liner notes"
    artist_row = kodi.artists[store.mapping(ARTIST).kodi_id]
    assert artist_row["description"] == "About the band"
    assert artist_row["art"]["fanart"].endswith("/Images/Backdrop/0?tag=ab")
    assert len(methods(kodi, "AudioLibrary.SetAlbumDetails")) == 2
    assert len(methods(kodi, "AudioLibrary.SetArtistDetails")) == 2
    applied = store.mapping("tc31").applied
    assert applied["dir"] == ALBUM and applied["tag"] == metadata.tag_hash(
        items[2], items[1]
    )
    # A second pass sends nothing and scans nothing.
    kodi.calls.clear()
    kodi.music_scanned.clear()
    kodi.music_folders.clear()
    store.invalidate(["tc31", ALBUM, ARTIST])
    backend.reconcile()
    assert not kodi.music_scanned
    assert not [m for m, _ in kodi.calls if m.startswith("AudioLibrary.Set")]


def test_a_first_import_under_repair_writes_only_the_played_song(store, backend, kodi):
    """The pass after a complete enumeration runs as a repair, and the first
    of them is the import itself: a row the scanner has just filed with the
    userdata the server holds is acknowledged, never written."""
    items = album_bundle(songs=3) + album_bundle(ALBUM2, ARTIST2, songs=2, prefix="u")
    items[2]["UserData"] = {
        "Played": True,
        "PlayCount": 4,
        "LastPlayedDate": "2026-07-10T19:17:42Z",
    }
    store.publish(items, library=LIB)
    backend.reconcile(repair=True)
    assert not store.pending()
    patches = methods(kodi, "AudioLibrary.SetSongDetails")
    assert len(patches) == 1 and patches[0]["playcount"] == 4
    assert owned_songs(kodi)["tc31"]["playcount"] == 4


def test_a_repair_sends_nothing_for_a_song_whose_userdata_matches(store, backend, kodi):
    """A song's desired state is its userdata and the readback shows all of
    it, so a moved payload hash is no reason to write: the setter would
    change nothing, and without song_date_added it re-stamps the song's
    dateAdded."""
    store.publish(album_bundle(songs=2), library=LIB)
    backend.reconcile()
    kodi.calls.clear()
    kodi.music_scanned.clear()
    kodi.music_folders.clear()
    # A field neither the tags nor the userdata read.
    store.publish([song("tc31", ALBUM, 1, Etag="moved")])
    backend.reconcile(repair=True)
    assert not kodi.music_scanned
    assert not methods(kodi, "AudioLibrary.SetSongDetails")
    assert not store.pending()


def test_a_repair_sends_nothing_for_an_album_whose_userdata_key_moved(
    store, backend, kodi
):
    """Jellyfin answers an album's UserData.Key with the key its user data
    was saved under or with its release group's, depending on its cache. No
    desired state reads the key, so a hash that took it in would have every
    repair rewrite those albums."""
    items = album_bundle(songs=2)
    items[1]["UserData"] = {"Key": "Band-Record", "PlayCount": 0, "Played": False}
    store.publish(items, library=LIB)
    backend.reconcile()
    kodi.calls.clear()
    kodi.music_scanned.clear()
    kodi.music_folders.clear()
    key = "MusicAlbum-MusicBrainzReleaseGroup-rg"
    store.publish([dict(items[1], UserData=dict(items[1]["UserData"], Key=key))])
    backend.reconcile(repair=True)
    assert not methods(kodi, "AudioLibrary.SetAlbumDetails")
    assert not store.pending()


def test_an_acknowledgement_of_the_whole_payload_still_counts(store, backend, kodi):
    """Rows acknowledged before the key left the digest carry the whole
    payload's: refused, the first repair would rewrite every album."""
    from kofin.sync.backends.api.store import _digest, payload_hash

    items = album_bundle(songs=2)
    items[1]["UserData"] = {"Key": "Band-Record", "PlayCount": 0, "Played": False}
    store.publish(items, library=LIB)
    backend.reconcile()
    record = store.records(pinned=False)[ALBUM]
    mapping = store.mapping(ALBUM)
    legacy = dict(mapping.applied, hash=_digest(record.item))
    assert store.remember(ALBUM, record.generation, mapping.kodi_id, legacy)
    kodi.calls.clear()
    kodi.music_scanned.clear()
    kodi.music_folders.clear()
    backend.reconcile(repair=True)
    assert not methods(kodi, "AudioLibrary.SetAlbumDetails")
    assert store.mapping(ALBUM).applied["hash"] == payload_hash(record.item)


def test_a_first_import_reads_no_song_payload_to_pick_its_directories(
    store, backend, kodi, monkeypatch
):
    """A song with no row is missing whatever its tags say: the directories
    of a first import are picked without one payload read."""
    store.publish(album_bundle(songs=3), library=LIB)
    before_the_scan = []
    payloads, payload = store.payloads, store.payload

    def many(item_ids):
        wanted = list(item_ids)
        if not kodi.music_scanned:
            before_the_scan.extend(wanted)
        return payloads(wanted)

    def one(item_id):
        if not kodi.music_scanned:
            before_the_scan.append(item_id)
        return payload(item_id)

    monkeypatch.setattr(store, "payloads", many)
    monkeypatch.setattr(store, "payload", one)
    backend.reconcile(repair=True)
    assert kodi.music_folders == [ALBUM]
    assert not before_the_scan
    assert not store.pending()


def test_a_pass_hashes_the_tags_of_each_song_once(store, backend, kodi, monkeypatch):
    """The directory picker and the applier both compare a song's tag hash;
    it is a payload walk, a tag build and a digest, made once a pass."""
    items = album_bundle(songs=3)
    store.publish(items, library=LIB)
    backend.reconcile()
    kodi.music_scanned.clear()
    kodi.music_folders.clear()
    store.invalidate([i["Id"] for i in items])
    hashed = []
    tag_hash = metadata.tag_hash

    def counting(item, album=None):
        hashed.append(item["Id"])
        return tag_hash(item, album)

    monkeypatch.setattr(metadata, "tag_hash", counting)
    backend.reconcile(repair=True)
    assert sorted(hashed) == ["tc31", "tc32", "tc33"]
    assert not kodi.music_scanned
    assert not store.pending()


def test_album_and_artist_art_is_written_before_any_play_count(store, backend, kodi):
    """A played song costs a setter each and a library has thousands; the
    covers and descriptions the scanner cannot derive do not wait for them."""
    items = album_bundle(songs=2)
    items[2]["UserData"] = {
        "Played": True,
        "PlayCount": 1,
        "LastPlayedDate": "2026-07-10T19:17:42Z",
    }
    store.publish(items, library=LIB)
    backend.reconcile(repair=True)
    assert [m for m, _ in kodi.calls if m.startswith("AudioLibrary.Set")] == [
        "AudioLibrary.SetAlbumDetails",
        "AudioLibrary.SetArtistDetails",
        "AudioLibrary.SetSongDetails",
    ]
    assert not store.pending()


def test_an_artist_whose_album_is_not_filed_yet_waits_for_its_row(
    store, backend, kodi, monkeypatch
):
    """Kodi makes an artist's row from the songs it files: a scan that filed
    none of the album leaves the artist pending, not settled without a row,
    so its art and biography arrive with the album."""
    store.publish(album_bundle(songs=2), library=LIB)
    scan_folder = kodi._scan_folder
    monkeypatch.setattr(kodi, "_scan_folder", lambda library, folder: None)
    with pytest.raises(RuntimeError, match="remain pending"):
        backend.reconcile()
    assert store.state(ARTIST).status == "pending"
    monkeypatch.setattr(kodi, "_scan_folder", scan_folder)
    backend.reconcile()
    assert not store.pending()
    (row,) = kodi.artists.values()
    assert row["description"] == "About the band"
    assert store.mapping(ARTIST).kodi_id == row["artistid"]


# A composer the album credits beside the band; whether a song of ours names
# it decides whether Kodi has a row of its name.
COMPOSER = "a7" * 16
COMPOSER_NAME = "Act " + COMPOSER[:2]
BAND_AND_COMPOSER = [
    {"Name": "Band", "Id": ARTIST},
    {"Name": COMPOSER_NAME, "Id": COMPOSER},
]


def composer_row(kodi):
    return next(
        (row for row in kodi.artists.values() if row["artist"] == COMPOSER_NAME),
        None,
    )


def named_by_songs(items):
    """The bundle's songs crediting the composer beside the band."""
    return [
        dict(
            item,
            ArtistItems=BAND_AND_COMPOSER,
            Artists=["Band", COMPOSER_NAME],
        )
        for item in items
        if item["Type"] == "Audio"
    ]


def test_an_artist_settled_without_a_row_is_patched_by_the_scan_that_names_it(
    store, backend, kodi
):
    """An artist an album credits but no song of ours names has no row in
    Kodi and is settled without one. The songs that later name it are
    scanned in a pass that has no reason of its own to plan the artist, whose
    payload has not moved: it joins that pass once Kodi lists its row."""
    items = album_bundle(songs=2)
    items[1]["ArtistItems"] = BAND_AND_COMPOSER
    store.publish(items + [artist(COMPOSER, COMPOSER_NAME)], library=LIB)
    backend.reconcile()
    assert not store.pending()
    assert composer_row(kodi) is None
    assert store.mapping(COMPOSER).kodi_id is None
    kodi.calls.clear()
    store.publish(named_by_songs(items))
    backend.reconcile()
    assert not store.pending()
    row = composer_row(kodi)
    assert row is not None
    assert row["description"] == "About the band"
    assert row["art"]["fanart"].endswith("/Images/Backdrop/0?tag=ab")
    assert store.mapping(COMPOSER).kodi_id == row["artistid"]
    # Looked up by its name: no listing of the library's artists.
    assert not [m for m, _ in _music_listings(kodi, store) if m.endswith("Artists")]


def test_an_artist_settled_without_a_row_is_patched_once_an_album_credits_it(
    store, backend, kodi
):
    """An artist no album credits is settled without a row even where its
    songs gave Kodi one. An album that comes to credit it is planned without
    a scan, its songs' tags being unchanged, and takes the artist with it."""
    items = album_bundle(songs=2)
    songs = named_by_songs(items)
    store.publish(items[:2] + songs + [artist(COMPOSER, COMPOSER_NAME)], library=LIB)
    backend.reconcile()
    assert not store.pending()
    assert composer_row(kodi)["description"] == ""
    assert store.mapping(COMPOSER).kodi_id is None
    kodi.music_scanned.clear()
    store.publish([dict(items[1], ArtistItems=BAND_AND_COMPOSER)])
    backend.reconcile()
    assert not store.pending()
    assert not kodi.music_scanned
    row = composer_row(kodi)
    assert row["description"] == "About the band"
    assert store.mapping(COMPOSER).kodi_id == row["artistid"]


def test_an_artist_joined_to_a_pass_stopped_before_it_is_still_owed(
    store, backend, kodi
):
    """Albums are acknowledged before artists are planned: a pass stopped
    between the two leaves the artist pending, since nothing of the next
    pass would bring it back."""
    items = album_bundle(songs=2)
    items[1]["ArtistItems"] = BAND_AND_COMPOSER
    store.publish(items + [artist(COMPOSER, COMPOSER_NAME)], library=LIB)
    backend.reconcile()
    store.publish(named_by_songs(items) + [dict(items[1], Overview="New notes")])
    applying = backend.progress.applying

    def stop_at_artists(kind, total):
        if kind == "MusicArtist":
            backend.abort = lambda: True
        applying(kind, total)

    backend.progress.applying = stop_at_artists
    with pytest.raises(InterruptedError):
        backend.reconcile()
    assert store.state(ALBUM).status == "applied"
    assert store.state(COMPOSER).status == "pending"
    backend.progress.applying = applying
    backend.abort = lambda: False
    backend.reconcile()
    assert not store.pending()
    assert composer_row(kodi)["description"] == "About the band"


@pytest.mark.parametrize(
    "name, spelled", [("Kömponist", "KÖMPONIST"), ("Straße", "STRASSE")]
)
def test_an_artist_kodi_names_in_another_case_outside_ascii_is_joined(
    store, backend, kodi, name, spelled
):
    """Kodi names a row after the songs' tags, which can spell an artist in
    another case than the server's artist item. Outside ASCII, Kodi's name
    filter misses such a row, and the artists of the crediting album's songs,
    compared casefolded, find it: a name whose casefold is ASCII (Straße)
    included."""
    items = album_bundle(songs=2)
    items[1]["ArtistItems"] = [
        {"Name": "Band", "Id": ARTIST},
        {"Name": name, "Id": COMPOSER},
    ]
    store.publish(items + [artist(COMPOSER, name)], library=LIB)
    backend.reconcile()
    assert store.mapping(COMPOSER).kodi_id is None
    kodi.calls.clear()
    tagged = [{"Name": "Band", "Id": ARTIST}, {"Name": spelled, "Id": COMPOSER}]
    store.publish(
        [
            dict(item, ArtistItems=tagged, Artists=["Band", spelled])
            for item in items
            if item["Type"] == "Audio"
        ]
    )
    backend.reconcile()
    assert not store.pending()
    (row,) = (r for r in kodi.artists.values() if r["artist"] == spelled)
    assert row["description"] == "About the band"
    assert store.mapping(COMPOSER).kodi_id == row["artistid"]
    album_dir = paths.music_dir(store.namespace, LIB, ALBUM)
    assert any(
        (params.get("filter") or {}).get("value") == album_dir
        for params in methods(kodi, "AudioLibrary.GetArtists")
    )


@pytest.mark.parametrize("name", [COMPOSER_NAME, "Ä" + COMPOSER_NAME[1:]])
def test_an_artist_kodi_still_has_no_row_of_stays_settled(store, backend, kodi, name):
    """An album of the pass that credits an artist Kodi still lists no row
    of leaves the artist as it was settled: nothing to plan, nothing sent,
    and no listing of the library's artists read for it."""
    items = album_bundle(songs=2)
    items[1]["ArtistItems"] = [
        {"Name": "Band", "Id": ARTIST},
        {"Name": name, "Id": COMPOSER},
    ]
    store.publish(items + [artist(COMPOSER, name)], library=LIB)
    backend.reconcile()
    settled = store.mapping(COMPOSER)
    assert settled.kodi_id is None
    kodi.calls.clear()
    store.publish([dict(items[1], Overview="New notes")])
    backend.reconcile()
    assert not store.pending()
    assert store.mapping(COMPOSER) == settled
    assert not methods(kodi, "AudioLibrary.SetArtistDetails")
    assert any(
        name in str(params.get("filter"))
        for params in methods(kodi, "AudioLibrary.GetArtists")
    )
    assert _music_listings(kodi, store) == []


def test_metadata_change_rescans_only_that_album_and_keeps_ids(store, backend, kodi):
    store.publish(
        album_bundle(songs=2) + album_bundle(ALBUM2, ARTIST2, 2, "u"), library=LIB
    )
    backend.reconcile()
    before = owned_songs(kodi)
    kodi.songs[before["tc31"]["songid"]]["playcount"] = 7
    kodi.music_scanned.clear()
    kodi.music_folders.clear()
    kodi.calls.clear()
    store.publish([song("tc31", ALBUM, 1, Name="Renamed")])
    backend.reconcile()
    assert kodi.music_folders == [ALBUM]
    after = owned_songs(kodi)
    # Same id, Kodi's own play count kept, the tag re-read.
    assert after["tc31"]["songid"] == before["tc31"]["songid"]
    assert after["tc31"]["title"] == "Renamed"
    assert after["tc31"]["playcount"] == 7
    # Kodi's count outran the server's: a local edit to deliver, never a
    # patch over it, and the song stays pending until it is delivered.
    assert not methods(kodi, "AudioLibrary.SetSongDetails")
    assert store.local_pending() == [("tc31", {"playcount": 7})]
    assert {i.item_id for i, _, _ in store.pending()} == {"tc31"}


def test_a_renamed_song_waits_for_a_scan_that_reads_its_directory(
    store, backend, kodi, monkeypatch
):
    """Kodi announces the end of a scan it was told to stop like any other,
    and a stopped scan never asks for the directories it had not reached:
    a song whose tags moved is acknowledged only once Kodi was handed its
    directory's listing, which the provider records."""
    store.publish(
        album_bundle(songs=2) + album_bundle(ALBUM2, ARTIST2, 2, "u"), library=LIB
    )
    backend.reconcile()
    assert not backend.music_owed
    before = store.mapping("tc31").applied["tag"]
    store.publish([song("tc31", ALBUM, 1, Name="Renamed")])
    scan_folder = kodi._scan_folder
    monkeypatch.setattr(kodi, "_scan_folder", lambda library, folder: None)
    with pytest.raises(RuntimeError, match="remain pending"):
        backend.reconcile()
    assert store.state("tc31").status == "pending"
    assert store.mapping("tc31").applied["tag"] == before
    # Only a compare of every song finds what an unread directory holds.
    assert LIB in backend.music_owed
    monkeypatch.setattr(kodi, "_scan_folder", scan_folder)
    kodi.music_folders.clear()
    backend.reconcile()
    assert kodi.music_folders == [ALBUM]
    assert owned_songs(kodi)["tc31"]["title"] == "Renamed"
    assert not store.pending()
    assert LIB in backend.music_checked


def test_server_userdata_patches_without_a_rescan(store, backend, kodi):
    store.publish(album_bundle(songs=2), library=LIB)
    backend.reconcile()
    kodi.music_scanned.clear()
    kodi.music_folders.clear()
    store.publish(
        [
            song(
                "tc31",
                ALBUM,
                1,
                UserData={"Played": True, "PlayCount": 2, "LastPlayedDate": None},
            )
        ]
    )
    backend.reconcile()
    assert not kodi.music_scanned
    patches = methods(kodi, "AudioLibrary.SetSongDetails")
    assert len(patches) == 1 and patches[0]["playcount"] == 2
    assert owned_songs(kodi)["tc31"]["playcount"] == 2
    assert not store.pending()


def test_a_play_count_reads_only_its_own_rows(store, backend, kodi, monkeypatch):
    """A play's user data is one song: its publish reads that song's
    placement, the pass reads that song's mapping and its own directory
    back from Kodi, and no song of the library beyond it."""
    from kofin.sync.backends.api import musicpass
    from kofin.sync.backends.api.readback import Readback
    from kofin.sync.backends.api.store import Store

    store.publish(album_bundle(songs=2), library=LIB)
    backend.reconcile()
    wheres, mappings, mappings_of, lost, whole, directories = [], [], [], [], [], []
    entries = Store._entries
    monkeypatch.setattr(
        Store,
        "_entries",
        lambda self, cursor, where, params: wheres.append(where)
        or entries(self, cursor, where, params),
    )
    all_mappings, some_mappings = Store.mappings, Store.mappings_of
    monkeypatch.setattr(
        Store,
        "mappings",
        lambda self, **kw: mappings.append(kw) or all_mappings(self, **kw),
    )
    monkeypatch.setattr(
        Store,
        "mappings_of",
        lambda self, ids: mappings_of.append(sorted(ids)) or some_mappings(self, ids),
    )
    monkeypatch.setattr(
        musicpass.MusicPass,
        "lost_songs",
        lambda self, *args: lost.append(args) or [],
    )
    songs, directory = Readback._songs, Readback.directory
    monkeypatch.setattr(
        Readback,
        "_songs",
        lambda self, library: whole.append(library) or songs(self, library),
    )
    monkeypatch.setattr(
        Readback,
        "directory",
        lambda self, library, folder: directories.append(folder)
        or directory(self, library, folder),
    )
    store.publish([song("tc31", ALBUM, 1, UserData={"Played": True, "PlayCount": 2})])
    assert wheres == ["removed IS NULL AND item_id IN (?)"]
    backend.reconcile()
    assert owned_songs(kodi)["tc31"]["playcount"] == 2
    assert mappings == []
    assert mappings_of == [["tc31"], ["tc31"]]
    assert lost == [] and whole == []
    # Read to plan the patch and again to confirm it.
    assert directories == [ALBUM, ALBUM]


@pytest.mark.parametrize("announced", ["music_finished", "music_cleaned"])
def test_kodis_music_scan_makes_the_next_pass_compare_every_song(
    store, backend, kodi, announced
):
    """A song Kodi dropped outside a pass (the viewer's own clean or rescan)
    is found by the next pass after Kodi announces it, whatever that pass
    came for."""
    store.publish(album_bundle(songs=2), library=LIB)
    backend.reconcile()
    del kodi.songs[owned_songs(kodi)["tc32"]["songid"]]
    store.publish([song("tc31", ALBUM, 1, UserData={"Played": True, "PlayCount": 2})])
    backend.reconcile()
    assert "tc32" not in owned_songs(kodi)
    setattr(backend.monitor, announced, getattr(backend.monitor, announced) + 1)
    store.publish([song("tc31", ALBUM, 1, UserData={"Played": True, "PlayCount": 3})])
    backend.reconcile()
    assert "tc32" in owned_songs(kodi)


def test_the_passs_own_scans_leave_the_library_checked(
    store, backend, kodi, monkeypatch
):
    """Kodi announces the end of the hold and of every directory scan the
    pass runs, and names no directory; none of them makes the next pass
    compare every song."""
    from kofin.sync.backends.api.readback import Readback

    store.publish(album_bundle(songs=2), library=LIB)
    backend.reconcile()
    # A new song is a directory scan, and two play counts are written
    # under the hold.
    store.publish(
        [
            song("tc31", ALBUM, 1, UserData={"Played": True, "PlayCount": 2}),
            song("tc32", ALBUM, 2, UserData={"Played": True, "PlayCount": 2}),
            song("tc33", ALBUM, 3),
        ],
        library=LIB,
    )
    kodi.music_scanned.clear()
    kodi.hold_tokens.clear()
    backend.reconcile()
    assert kodi.music_scanned and kodi.hold_tokens == ["music"]
    assert owned_songs(kodi)["tc32"]["playcount"] == 2
    whole = []
    songs = Readback._songs
    monkeypatch.setattr(
        Readback,
        "_songs",
        lambda self, library: whole.append(library) or songs(self, library),
    )
    store.publish([song("tc31", ALBUM, 1, UserData={"Played": True, "PlayCount": 3})])
    backend.reconcile()
    assert owned_songs(kodi)["tc31"]["playcount"] == 3
    assert whole == []


def test_a_scan_that_fails_part_way_has_the_next_pass_compare_every_song(
    store, backend, kodi, monkeypatch
):
    """The parts a failed scan finished re-listed their directories, and the
    pass never checked them for lost songs: their announcements are not the
    pass's own."""
    store.publish(album_bundle(songs=2), library=LIB)
    backend.reconcile()
    scan = backend.scan

    def finished_then_failed(directories, scanner="video", **kwargs):
        scan(directories, scanner, **kwargs)
        if scanner == "music":
            # The finished part's listing lost a song it should have
            # re-filed, and a later part was refused.
            del kodi.songs[owned_songs(kodi)["tc31"]["songid"]]
            raise RuntimeError("Kodi refused AudioLibrary.Scan")

    monkeypatch.setattr(backend, "scan", finished_then_failed)
    store.publish(album_bundle(songs=3), library=LIB)
    with pytest.raises(RuntimeError):
        backend.reconcile()
    assert "tc31" not in owned_songs(kodi)
    monkeypatch.setattr(backend, "scan", scan)
    store.publish([song("tc32", ALBUM, 2, UserData={"Played": True, "PlayCount": 2})])
    backend.reconcile()
    assert "tc31" in owned_songs(kodi)


def test_a_removals_scan_has_the_next_pass_compare_every_song(
    store, backend, kodi, monkeypatch
):
    """A pass that only removes songs scans their directories without
    checking what else the listing kept."""
    from kofin.core import kodirpc

    store.publish(
        album_bundle(songs=3) + album_bundle(ALBUM2, ARTIST2, 1, "u"), library=LIB
    )
    backend.reconcile()
    call = kodirpc.call

    def scan_loses_a_song(method, params):
        result = call(method, params)
        if method == "AudioLibrary.Scan" and "tc32" in owned_songs(kodi):
            del kodi.songs[owned_songs(kodi)["tc32"]["songid"]]
        return result

    monkeypatch.setattr(kodirpc, "call", scan_loses_a_song)
    store.publish([], removed=["tc33"])
    backend.reconcile()
    assert set(owned_songs(kodi)) == {"tc31", "ud41"}
    monkeypatch.setattr(kodirpc, "call", call)
    store.publish(
        [song("ud41", ALBUM2, 1, ARTIST2, UserData={"Played": True, "PlayCount": 2})]
    )
    backend.reconcile()
    assert set(owned_songs(kodi)) == {"tc31", "tc32", "ud41"}


def test_one_song_is_written_without_holding_the_scanner(store, backend, kodi):
    """One setter refreshes the home widgets once, as the end of a hold
    would, and the hold is a scan of its own."""
    store.publish(album_bundle(songs=2), library=LIB)
    backend.reconcile()
    kodi.hold_tokens.clear()
    store.publish([song("tc31", ALBUM, 1, UserData={"Played": True, "PlayCount": 2})])
    backend.reconcile()
    assert len(methods(kodi, "AudioLibrary.SetSongDetails")) == 1
    assert not kodi.hold_tokens


def test_song_removal_is_the_directory_listed_without_it(store, backend, kodi):
    store.publish(
        album_bundle(songs=3) + album_bundle(ALBUM2, ARTIST2, 1, "u"), library=LIB
    )
    backend.reconcile()
    kodi.music_scanned.clear()
    kodi.music_folders.clear()
    store.publish([], removed=["tc33"])
    backend.reconcile()
    assert kodi.music_folders == [ALBUM]
    assert set(owned_songs(kodi)) == {"tc31", "tc32", "ud41"}
    assert not store.pending()
    assert store.state("tc33").status == "applied"
    # The album and artist stay while a song of theirs remains.
    assert len(kodi.albums) == 2 and len(kodi.artists) == 2


def test_last_song_takes_album_and_artist_with_it(store, backend, kodi):
    store.publish(
        album_bundle(songs=1) + album_bundle(ALBUM2, ARTIST2, 1, "u"), library=LIB
    )
    backend.reconcile()
    kodi.music_scanned.clear()
    kodi.music_folders.clear()
    store.publish([], removed=["tc31", ALBUM, ARTIST])
    backend.reconcile()
    assert kodi.music_folders == [ALBUM]
    assert set(owned_songs(kodi)) == {"ud41"}
    assert len(kodi.albums) == 1 and len(kodi.artists) == 1
    assert not store.pending()
    assert store.mapping(ALBUM) is None and store.mapping(ARTIST) is None


def test_whole_library_removal_scans_every_emptied_directory_in_one_scan(
    store, backend, kodi
):
    items = album_bundle(songs=2) + album_bundle(ALBUM2, ARTIST2, 2, "u")
    other = album_bundle("a7" * 16, "b8" * 16, 1, "v")
    membership = {i["Id"]: LIB for i in items}
    membership.update({i["Id"]: LIB2 for i in other})
    store.publish(items + other, membership=membership, complete_libraries=[LIB, LIB2])
    backend.reconcile()
    assert len(owned_songs(kodi)) == 5
    kodi.music_scanned.clear()
    kodi.music_folders.clear()
    kodi.calls.clear()
    store.publish([], library=LIB)
    backend.reconcile()
    # One scan, whose part named both emptied directories: that is how Kodi
    # was told to visit them.
    assert kodi.music_scanned == [paths.music_part(store.namespace, LIB, 0)]
    assert sorted(kodi.music_folders) == sorted([ALBUM, ALBUM2])
    assert set(owned_songs(kodi)) == {"va71"}
    assert len(kodi.albums) == 1 and len(kodi.artists) == 1
    assert not store.pending()
    assert not methods(kodi, "VideoLibrary.SetSourceContent")
    assert not methods(kodi, "AudioLibrary.Clean")
    # The other library's rows were read, not re-scanned.
    assert store.mapping("va71").kodi_id in kodi.songs


def test_unconfirmed_song_removal_stays_pending(store, backend, kodi):
    store.publish(album_bundle(songs=2), library=LIB)
    backend.reconcile()
    kodi.accept_without_apply = True
    directory = paths.music_dir(store.namespace, LIB, ALBUM)
    # The scan "succeeds" but the listing Kodi reads still names the song.
    kodi.listings[directory] = kodi._listing(LIB, ALBUM)
    store.publish([], removed=["tc32"])
    with pytest.raises(RuntimeError):
        backend.reconcile()
    assert {i.item_id for i, _, _ in store.pending()} == {"tc32"}
    assert "tc32" in owned_songs(kodi)


def test_a_song_moved_between_albums_rescans_both_directories(store, backend, kodi):
    store.publish(
        album_bundle(songs=2) + album_bundle(ALBUM2, ARTIST2, 1, "u"), library=LIB
    )
    backend.reconcile()
    old_row = owned_songs(kodi)["tc32"]
    kodi.music_scanned.clear()
    kodi.music_folders.clear()
    store.publish([song("tc32", ALBUM2, 2, ARTIST2)])
    backend.reconcile()
    # The directory it joined has rows and lacks this song, which is added to
    # them before the directory is listed. The one it left is scanned after,
    # so the same part is asked three times.
    part = paths.music_part(store.namespace, LIB, 0)
    assert kodi.music_scanned == [part, part, part]
    assert kodi.music_missing == [ALBUM2]
    assert kodi.music_folders == [ALBUM2, ALBUM]
    songs = owned_songs(kodi)
    assert songs["tc32"]["file"] == paths.playback_url(
        store.namespace, "Audio", LIB, "tc32", ALBUM2, "flac"
    )
    assert songs["tc32"]["songid"] != old_row["songid"]
    assert len([r for r in kodi.songs.values() if song_id_of(r["file"]) == "tc32"]) == 1
    assert store.mapping("tc32").applied["dir"] == ALBUM2
    assert not store.pending()


def test_a_directory_that_lost_songs_heals_on_the_next_pass(store, backend, kodi):
    store.publish(album_bundle(songs=3), library=LIB)
    backend.reconcile()
    directory = paths.music_dir(store.namespace, LIB, ALBUM)
    # A listing that failed half way: Kodi kept one row of three.
    kodi.listings[directory] = kodi._listing(LIB, ALBUM)[:1]
    kodi.music_scan(directory)
    assert len(kodi.songs) == 1
    del kodi.listings[directory]
    # Nothing pending names the two lost songs: the next pass that touches
    # the library's music finds them by comparing what it acknowledged with
    # what Kodi holds.
    assert not store.pending()
    store.publish([song("tc31", number=1, Name="Renamed")])
    kodi.music_scanned.clear()
    kodi.music_folders.clear()
    backend.reconcile()
    assert kodi.music_folders == [ALBUM]
    assert set(owned_songs(kodi)) == {"tc31", "tc32", "tc33"}
    assert not store.pending()


def test_songs_without_an_album_file_under_their_artists_singles(store, backend, kodi):
    items = [artist(), song("s1", None, 1), song("s2", None, 2)]
    store.publish(items, library=LIB)
    backend.reconcile()
    folder = paths.SINGLES + ARTIST
    assert store.entry("s1").parent_id == folder
    songs = owned_songs(kodi)
    assert songs["s1"]["file"] == paths.playback_url(
        store.namespace, "Audio", LIB, "s1", folder, "flac"
    )
    assert not store.pending()
    # The artist is credited by no album of ours: mapped by name if Kodi has
    # it, applied without a row otherwise -- never left pending.
    assert store.state(ARTIST).status == "applied"


def test_two_libraries_merge_an_album_into_one_row_that_one_of_them_owns(
    store, backend, kodi
):
    items = album_bundle(songs=1)
    # The same artist, and an album with the same MusicBrainz id: Kodi makes
    # one album row of the two directories.
    twin = album_bundle(ALBUM2, ARTIST, 1, "u", Overview="Other notes")[1:]
    twin[0]["ProviderIds"] = items[1]["ProviderIds"]
    membership = {i["Id"]: LIB for i in items}
    membership.update({i["Id"]: LIB2 for i in twin})
    store.publish(items + twin, membership=membership, complete_libraries=[LIB, LIB2])
    backend.reconcile()
    assert len(kodi.albums) == 1
    assert store.mapping(ALBUM).kodi_id == store.mapping(ALBUM2).kodi_id
    assert not store.pending()
    # One description, not a fight between two every pass.
    row = next(iter(kodi.albums.values()))
    assert row["description"] in ("Liner notes", "Other notes")
    kodi.calls.clear()
    store.invalidate([ALBUM, ALBUM2])
    backend.reconcile()
    assert not methods(kodi, "AudioLibrary.SetAlbumDetails")


def test_music_readback_pages_and_acknowledges_in_batches(
    store, backend, kodi, monkeypatch
):
    from kofin.sync import private
    from kofin.sync.backends.api import readback

    monkeypatch.setattr(readback, "PAGE", 7)
    opens = []
    original = private.Database.__enter__

    def counting(self):
        opens.append(1)
        return original(self)

    items = [artist(), album()]
    for number in range(1, 31):
        items.append(
            song(
                "t%02d" % number,
                ALBUM,
                number,
                UserData={"Played": True, "PlayCount": number},
            )
        )
    store.publish(items, library=LIB)
    monkeypatch.setattr(private.Database, "__enter__", counting)
    backend.reconcile()
    assert not store.pending()
    assert len(methods(kodi, "AudioLibrary.SetSongDetails")) == 30
    listings = [
        p
        for p in methods(kodi, "AudioLibrary.GetSongs")
        if "properties" in p and p["limits"]["end"] > p["limits"]["start"]
    ]
    # Paged seven at a time, read whole a few times a pass, never per row.
    # A call that asks for no property is a count: the first-run gate's, and
    # the bar's during a scan.
    assert all(p["limits"]["end"] - p["limits"]["start"] == 7 for p in listings)
    assert len(listings) < 30
    # Thirty songs, and the opens do not follow them: the plan of the scan
    # and its one part are a handful more whatever the library holds.
    assert len(opens) < 48


def test_a_song_marked_unplayed_keeps_the_stamp_kodi_cannot_clear(store, backend, kodi):
    """Kodi's song setter cannot clear a last-played stamp, so a song marked
    unplayed keeps it and the pass does not ask for it empty."""
    items = album_bundle(songs=1)
    items[2]["UserData"] = {
        "Played": True,
        "PlayCount": 1,
        "LastPlayedDate": "2026-07-10T19:17:42Z",
    }
    store.publish(items, library=LIB)
    backend.reconcile()
    row = next(iter(kodi.songs.values()))
    assert row["playcount"] == 1 and row["lastplayed"]
    stamp = row["lastplayed"]
    items[2]["UserData"] = {"Played": False, "PlayCount": 0}
    store.publish([items[2]])
    backend.reconcile()
    assert row["playcount"] == 0 and row["lastplayed"] == stamp
    assert not store.pending()


def test_a_song_rebuilt_at_zero_keeps_its_played_mark_on_the_server(
    store, backend, kodi
):
    """Kodi has no way to unmark a song, so a played song at zero is a row a
    scan built again, never the viewer. Read as an edit, a wiped and
    re-imported library clears the mark of every played song on the server."""
    items = album_bundle(songs=1)
    items[2]["UserData"] = {
        "Played": True,
        "PlayCount": 4,
        "LastPlayedDate": "2026-07-10T19:17:42Z",
    }
    store.publish(items, library=LIB)
    backend.reconcile()
    row = next(iter(kodi.songs.values()))
    assert row["playcount"] == 4
    row["playcount"] = 0
    backend.reconcile(repair=True)
    assert store.local_pending() == []
    assert row["playcount"] == 4
    assert not store.pending()


def test_a_play_whose_acknowledgement_was_lost_is_no_viewers_play(
    store, backend, kodi, monkeypatch
):
    """The pass files a play and stops before its commit; the server takes
    the play back. The row holds the pass's own write, not the viewer's."""
    items = album_bundle(songs=1)
    items[2]["UserData"] = {"Played": False, "PlayCount": 0}
    store.publish(items, library=LIB)
    backend.reconcile()
    row = next(iter(kodi.songs.values()))
    items[2]["UserData"] = {"Played": True, "PlayCount": 1}
    store.publish([items[2]])
    remember_many = store.remember_many
    monkeypatch.setattr(store, "remember_many", lambda rows: 0)
    backend.reconcile()
    monkeypatch.setattr(store, "remember_many", remember_many)
    assert row["playcount"] == 1

    items[2]["UserData"] = {"Played": False, "PlayCount": 0}
    store.publish([items[2]])
    backend.reconcile()
    assert store.local_pending() == []
    assert row["playcount"] == 0


def test_music_patch_failure_keeps_the_song_pending(store, backend, kodi):
    items = album_bundle(songs=1)
    items[2]["UserData"] = {"Played": True, "PlayCount": 1}
    store.publish(items, library=LIB)
    kodi.fail = "AudioLibrary.SetSongDetails"
    with pytest.raises(RuntimeError):
        backend.reconcile()
    assert {i.item_id for i, _, _ in store.pending()} == {"tc31"}
    kodi.fail = ""
    kodi.music_scanned.clear()
    kodi.music_folders.clear()
    backend.reconcile()
    assert not store.pending()
    assert not kodi.music_scanned
    assert owned_songs(kodi)["tc31"]["playcount"] == 1


def test_video_and_music_libraries_share_one_pass(store, backend, kodi):
    membership = {"a": LIB}
    items = [movie()] + album_bundle(songs=1)
    membership.update({i["Id"]: LIB2 for i in items[1:]})
    store.publish(items, membership=membership, complete_libraries=[LIB, LIB2])
    backend.reconcile()
    assert not store.pending()
    assert kodi.scanned == [paths.library_dir(store.namespace, LIB, "movies")]
    assert kodi.music_scanned == [paths.music_part(store.namespace, LIB2, 0)]
    assert artist_key(" Band ") == "band"


def test_album_and_artist_art_follows_the_scans(store, backend, kodi):
    """Albums and artists are applied after the new-content scans, and a
    song's play count after those."""
    membership = {"a": LIB}
    items = [movie()] + album_bundle(songs=2)
    items[3]["UserData"] = {
        "Played": True,
        "PlayCount": 1,
        "LastPlayedDate": "2026-07-10T19:17:42Z",
    }
    membership.update({i["Id"]: LIB2 for i in items[1:]})
    store.publish(items, membership=membership, complete_libraries=[LIB, LIB2])
    backend.reconcile(repair=True)
    assert not store.pending()
    order = [
        m
        for m, _ in kodi.calls
        if m.startswith("AudioLibrary.Set")
        or m in ("VideoLibrary.Scan", "AudioLibrary.Scan")
    ]
    video_scan = order.index("VideoLibrary.Scan")
    audio_scan = order.index("AudioLibrary.Scan")
    album_set = order.index("AudioLibrary.SetAlbumDetails")
    artist_set = order.index("AudioLibrary.SetArtistDetails")
    song_set = order.index("AudioLibrary.SetSongDetails")
    assert video_scan < audio_scan < album_set < artist_set < song_set
    assert order.count("AudioLibrary.SetAlbumDetails") == 1
    assert order.count("AudioLibrary.SetArtistDetails") == 1


def test_a_pass_with_no_video_scan_keeps_one_hold_and_its_order(store, backend, kodi):
    items = album_bundle(songs=2)
    items[2]["UserData"] = {"Played": True, "PlayCount": 1}
    store.publish(items, library=LIB)
    backend.reconcile(repair=True)
    assert kodi.hold_tokens == ["music"]
    assert not store.pending()


def test_a_new_service_does_not_compare_every_song_for_a_play_count(
    store, backend, kodi, monkeypatch
):
    """A service starts with nothing compared. A play count still reads that
    song's directory, not the library."""
    from kofin.sync.backends.api.native import Native
    from kofin.sync.backends.api.readback import Readback

    store.publish(album_bundle(songs=2), library=LIB)
    backend.reconcile()
    second = Native(store)
    kodi.monitor = second.monitor
    folders, songs = [], []
    read_folders, read_songs = Readback.folders, Readback._songs
    monkeypatch.setattr(
        Readback,
        "folders",
        lambda self, library: folders.append(library) or read_folders(self, library),
    )
    monkeypatch.setattr(
        Readback,
        "_songs",
        lambda self, library: songs.append(library) or read_songs(self, library),
    )
    kodi.music_scanned.clear()
    store.publish([song("tc31", ALBUM, 1, UserData={"Played": True, "PlayCount": 2})])
    second.reconcile()
    assert folders == [] and songs == []
    assert kodi.music_scanned == []
    assert owned_songs(kodi)["tc31"]["playcount"] == 2


def test_a_repair_still_compares_every_song(store, backend, kodi):
    store.publish(album_bundle(songs=2), library=LIB)
    backend.reconcile()
    del kodi.songs[owned_songs(kodi)["tc32"]["songid"]]
    backend.reconcile(repair=True)
    assert "tc32" in owned_songs(kodi)
    assert not store.pending()


def test_an_album_payload_change_compares_its_own_songs(store, backend, kodi):
    """A moved album has the songs placed in its directory compared, read
    with it. A song Kodi lost from another album waits for a pass that
    compares the whole library."""
    store.publish(
        album_bundle(songs=1) + album_bundle(ALBUM2, ARTIST2, 1, "u"), library=LIB
    )
    backend.reconcile()
    gone = "u%s1" % ALBUM2[:2]
    del kodi.songs[owned_songs(kodi)[gone]["songid"]]
    store.publish([album(ALBUM, Overview="Moved notes")])
    backend.reconcile()
    assert not backend.music.read_library
    assert gone not in owned_songs(kodi)
    backend.music_sweep = True
    store.publish([album(ALBUM, Overview="Moved again")])
    backend.reconcile()
    assert backend.music.read_library
    assert gone in owned_songs(kodi)
    assert not store.pending()


def test_a_wide_pass_still_compares_every_song(store, backend, kodi, monkeypatch):
    from kofin.sync.backends.api.readback import Readback

    monkeypatch.setattr(Readback, "WHOLE_LIBRARY_FOLDERS", 1)
    store.publish(album_bundle(songs=2), library=LIB)
    backend.reconcile()
    del kodi.songs[owned_songs(kodi)["tc32"]["songid"]]
    store.publish([song("tc31", ALBUM, 1, UserData={"Played": True, "PlayCount": 2})])
    backend.reconcile()
    assert "tc32" in owned_songs(kodi)
    assert owned_songs(kodi)["tc31"]["playcount"] == 2


def test_a_song_only_pass_does_not_read_collections(store, backend, kodi, monkeypatch):
    from kofin.sync.backends.api.store import Store

    store.publish(album_bundle(songs=1) + [boxset("box", "Solo", ["a"])], library=LIB)
    backend.reconcile()
    assert not store.pending()
    asked = []
    records = Store.records

    def spy(self, *args, **kwargs):
        asked.append(args[0] if args else kwargs.get("kind"))
        return records(self, *args, **kwargs)

    monkeypatch.setattr(Store, "records", spy)
    store.publish([song("tc31", ALBUM, 1, UserData={"Played": True, "PlayCount": 2})])
    backend.reconcile()
    assert "BoxSet" not in asked
    assert owned_songs(kodi)["tc31"]["playcount"] == 2


def test_removing_a_music_library_does_not_clear_video(store, backend, kodi):
    store.publish(album_bundle(songs=2), library=LIB)
    backend.reconcile()
    kodi.calls.clear()
    store.publish([], library=LIB)
    backend.reconcile()
    assert not methods(kodi, "VideoLibrary.SetSourceContent")
    assert owned_songs(kodi) == {}
    assert not store.pending()


def test_new_content_is_scanned_before_metadata(store, backend, kodi):
    """A new movie, a new episode and a new album are scanned first, then
    the album a song was renamed in. Album and artist setters follow every
    music scan and come before the extras of a movie that already has a
    row; a song's play count is last."""
    store.publish(show_bundle() + [movie("kept")] + album_bundle(songs=2), library=LIB)
    backend.reconcile()
    assert not store.pending()
    feature = {
        "Id": "x1",
        "Name": "Trailer",
        "Container": "mkv",
        "RunTimeTicks": 60000000,
    }
    kodi.calls.clear()
    kodi.scanned.clear()
    kodi.music_scanned.clear()
    kodi.music_folders.clear()
    # A batch, not a complete listing: absence would remove the show.
    store.publish(
        [
            movie("n"),
            episode("ea13", SHOW, 1, 3),
            movie("kept", SpecialFeatures=[feature]),
            song("tc31", ALBUM, 1, UserData={"Played": True, "PlayCount": 2}),
            song("tc32", ALBUM, 2, Name="Renamed"),
        ]
        + album_bundle(ALBUM2, ARTIST2, 1, "u"),
        membership=LIB,
    )
    backend.reconcile()
    assert not store.pending()
    hold = paths.hold_dir(store.namespace, "music")
    scans = [
        (method, params["directory"])
        for method, params in kodi.calls
        if method in ("VideoLibrary.Scan", "AudioLibrary.Scan")
        and params.get("directory") != hold
    ]
    assert scans == [
        ("VideoLibrary.Scan", paths.movie_dir(store.namespace, LIB, "n")),
        ("VideoLibrary.Scan", paths.show_dir(store.namespace, LIB, SHOW)),
        ("AudioLibrary.Scan", paths.music_part(store.namespace, LIB, 0)),
        ("AudioLibrary.Scan", paths.music_part(store.namespace, LIB, 0)),
        ("VideoLibrary.Scan", paths.movie_dir(store.namespace, LIB, "kept")),
    ]
    assert kodi.music_folders == [ALBUM2, ALBUM]

    def at(method):
        for index, (name, _params) in enumerate(kodi.calls):
            if name == method:
                return index
        raise AssertionError(method)

    extra = next(
        index
        for index, (name, params) in enumerate(kodi.calls)
        if name == "VideoLibrary.Scan"
        and params["directory"] == paths.movie_dir(store.namespace, LIB, "kept")
    )
    last_music_scan = max(
        index
        for index, (name, params) in enumerate(kodi.calls)
        if name == "AudioLibrary.Scan" and params.get("directory") != hold
    )
    assert (
        last_music_scan
        < at("AudioLibrary.SetAlbumDetails")
        < at("AudioLibrary.SetArtistDetails")
        < extra
        < at("AudioLibrary.SetSongDetails")
    )
    setters = methods(kodi, "AudioLibrary.SetSongDetails")
    assert len(setters) == 1 and setters[0]["playcount"] == 2
    assert owned_songs(kodi)["tc31"]["playcount"] == 2


# -- provider, serializer, identity, coordinator ------------------------------


def five_albums():
    """Five albums of one song each, created a day apart, newest first in
    the catalogue so that only the label can order them."""
    items = []
    for day in (5, 4, 3, 2, 1):
        album_id = ("%02x" % (0xA0 + day)) * 16
        artist_id = ("%02x" % (0xB0 + day)) * 16
        items += album_bundle(
            album_id,
            artist_id,
            songs=1,
            prefix="d%d" % day,
            Name="Record %d" % day,
            DateCreated="2024-01-%02dT00:00:00.00Z" % day,
            ProviderIds={},
        )
    for item in items:
        if item["Type"] == "Audio":
            item["Album"] = "Record " + item["Id"][1]
    return items, [("%02x" % (0xA0 + day)) * 16 for day in (1, 2, 3, 4, 5)]


def test_a_scan_visits_its_directories_a_part_at_a_time_in_label_order(
    store, backend, kodi, monkeypatch
):
    """Kodi's directory cache holds fifty listings, and what is still in it
    when a scan ends is what the scanner's second look at each album is
    answered from: the directories go to the scanner a part at a time, each
    part a scan of its own, in the order one listing would have had them."""
    monkeypatch.setattr(paths, "MUSIC_PART", 2)
    items, oldest_first = five_albums()
    store.publish(items, library=LIB)
    backend.reconcile(repair=True)
    assert not store.pending()
    assert kodi.music_scanned == [
        paths.music_part(store.namespace, LIB, n) for n in range(3)
    ]
    # Oldest first on the server's creation date, so that Kodi, which
    # numbers albums as it adds them, has the newest at the top.
    assert kodi.music_folders == oldest_first
    assert len(owned_songs(kodi)) == 5
    # A change in one of the five is a scan of that one directory.
    kodi.music_scanned.clear()
    kodi.music_folders.clear()
    changed = next(i for i in items if i["Id"] == "d3a31")
    store.publish([dict(changed, Name="Renamed")])
    backend.reconcile()
    assert kodi.music_scanned == [paths.music_part(store.namespace, LIB, 0)]
    assert kodi.music_folders == [oldest_first[2]]
    assert owned_songs(kodi)["d3a31"]["title"] == "Renamed"
    assert not store.pending()


def test_a_part_is_never_a_directory_below_the_music_root():
    """Kodi takes a directory it is asked to scan to exist from its cached
    listing of the parent when it has one, and it lists a music root on its
    own account, so a part below the root would be skipped as missing once
    that listing is cached. The parts have a parent of their own, which
    nothing lists but a request for it."""
    key, library = "a" * 32, "b" * 32
    root = paths.library_dir(key, library, "music")
    part = paths.music_part(key, library, 7)
    assert not part.startswith(root)
    assert part.startswith(paths.walk_dir(key, library))
    located = paths.parse(part)
    assert (located.key, located.library, located.content) == (key, library, "music")
    assert located.walk and located.part == 7 and located.folder is None
    parent = paths.parse(paths.walk_dir(key, library))
    assert parent.walk and parent.part is None
    # An album directory and the root are neither.
    assert not paths.parse(root).walk
    assert not paths.parse(paths.music_dir(key, library, "c" * 32)).walk


def test_the_provider_lists_a_part_from_the_plan_and_the_parent_names_every_part(
    store, monkeypatch
):
    from kofin.plugin.router import Request
    from kofin.sync.backends.api import provider, walk

    monkeypatch.setattr(paths, "MUSIC_PART", 2)
    items, oldest_first = five_albums()
    store.publish(items, library=LIB)
    rendered = []
    monkeypatch.setattr(
        provider.xbmcplugin,
        "addDirectoryItems",
        lambda h, entries, n: rendered.append(list(entries)),
    )
    monkeypatch.setattr(provider.xbmcplugin, "setContent", lambda h, c: None)
    monkeypatch.setattr(provider.xbmcplugin, "endOfDirectory", lambda h, **k: None)
    key = store.namespace

    def listed(url):
        provider.serve(Request(url, 1, {}))
        return [(entry[0], entry[2]) for entry in rendered[-1]]

    # Nothing planned: a part lists nothing and the parent names no part.
    assert listed(paths.music_part(key, LIB, 0)) == []
    assert listed(paths.walk_dir(key, LIB)) == []
    # The root lists every directory.
    everything = [(paths.music_dir(key, LIB, f), True) for f in oldest_first]
    assert listed(paths.library_dir(key, LIB, "music")) == everything
    # A plan of three of the five: two parts, in the plan's order.
    wanted = [oldest_first[4], oldest_first[0], oldest_first[2]]
    rows = walk.rows(store, LIB, wanted)
    assert [folder for folder, _ in rows] == [
        oldest_first[0],
        oldest_first[2],
        oldest_first[4],
    ]
    store.plan_walk(LIB, rows)
    assert listed(paths.music_part(key, LIB, 0)) == [
        (paths.music_dir(key, LIB, oldest_first[0]), True),
        (paths.music_dir(key, LIB, oldest_first[2]), True),
    ]
    assert listed(paths.music_part(key, LIB, 1)) == [
        (paths.music_dir(key, LIB, oldest_first[4]), True)
    ]
    assert listed(paths.music_part(key, LIB, 2)) == []
    assert listed(paths.walk_dir(key, LIB)) == [
        (paths.music_part(key, LIB, 0), True),
        (paths.music_part(key, LIB, 1), True),
    ]
    # A later plan replaces it.
    store.plan_walk(LIB, rows[:1])
    assert listed(paths.music_part(key, LIB, 1)) == []
    assert store.walk_size(LIB) == 1


def test_music_provider_lists_folders_with_tombstones_and_never_fails(
    store, monkeypatch
):
    from kofin.plugin.router import Request
    from kofin.sync.backends.api import provider

    items = album_bundle(songs=2) + album_bundle(ALBUM2, ARTIST2, 1, "u")
    items[2]["IndexNumber"] = "x"  # a malformed payload: the row survives reduced
    store.publish(items, library=LIB)
    rendered = []
    ended = []
    monkeypatch.setattr(
        provider.xbmcplugin,
        "addDirectoryItems",
        lambda h, entries, n: rendered.append(list(entries)),
    )
    monkeypatch.setattr(provider.xbmcplugin, "setContent", lambda h, c: None)
    monkeypatch.setattr(
        provider.xbmcplugin, "endOfDirectory", lambda h, **k: ended.append(k)
    )
    root = paths.library_dir(store.namespace, LIB, "music")
    provider.serve(Request(root, 1, {}))
    assert [e[0] for e in rendered[-1]] == [
        paths.music_dir(store.namespace, LIB, ALBUM),
        paths.music_dir(store.namespace, LIB, ALBUM2),
    ]
    provider.serve(Request(paths.music_dir(store.namespace, LIB, ALBUM), 1, {}))
    assert [e[0] for e in rendered[-1]] == [
        paths.playback_url(store.namespace, "Audio", LIB, "tc31", ALBUM, "flac"),
        paths.playback_url(store.namespace, "Audio", LIB, "tc32", ALBUM, "flac"),
    ]
    assert all(k.get("succeeded") is True for k in ended)
    # Every song of the second album is removed: its directory stays listed
    # at the root, empty, until the scan has emptied it in Kodi.
    store.publish([], removed=["ud41"])
    provider.serve(Request(root, 1, {}))
    assert [e[0] for e in rendered[-1]][-1] == paths.music_dir(
        store.namespace, LIB, ALBUM2
    )
    provider.serve(Request(paths.music_dir(store.namespace, LIB, ALBUM2), 1, {}))
    assert rendered[-1] == []
    # The store unreadable: Kodi's own rows are listed back, not nothing.
    broken = {"on": True}
    original_records = provider.Store.records

    def records(self, *a, **k):
        if broken["on"]:
            raise OSError("locked")
        return original_records(self, *a, **k)

    monkeypatch.setattr(provider.Store, "records", records)
    monkeypatch.setattr(
        provider.kodirpc,
        "call",
        lambda m, p=None: {
            "songs": [
                {
                    "file": paths.playback_url(
                        store.namespace, "Audio", LIB, "tc31", ALBUM, "flac"
                    ),
                    "title": "Kept",
                    "artist": ["Band"],
                    "album": "Record",
                }
            ],
            "limits": {"total": 1},
        },
    )
    provider.serve(Request(paths.music_dir(store.namespace, LIB, ALBUM), 1, {}))
    assert len(rendered[-1]) == 1 and ended[-1]["succeeded"] is True
    broken["on"] = False
    # The root listing of the whole plugin names the music root.
    provider.serve(Request(paths.root(store.namespace), 1, {}))
    assert root in [e[0] for e in rendered[-1]]
    resolved = []
    monkeypatch.setattr(
        provider.xbmcplugin, "setResolvedUrl", lambda h, ok, li: resolved.append(ok)
    )
    provider.serve(
        Request(
            paths.music_dir(store.namespace, LIB, ALBUM2),
            1,
            {"kodi_action": "check_exists", "id": "ud41"},
        )
    )
    provider.serve(
        Request(
            paths.music_dir(store.namespace, LIB, ALBUM),
            1,
            {"kodi_action": "check_exists", "id": "tc31"},
        )
    )
    assert resolved == [False, True]


def test_song_tags_hash_moves_for_tags_only_and_the_row_is_marked_loaded(
    monkeypatch,
):
    from unittest.mock import Mock

    item = song("t1", UserData={"Played": True, "PlayCount": 3})
    base = metadata.tag_hash(item, album())
    assert metadata.tag_hash(song("t1"), album()) == base
    assert metadata.tag_hash(song("t1", Name="Other"), album()) != base
    assert metadata.tag_hash(song("t1"), album(ProviderIds={})) != base
    tags = metadata.song_tags(item, album())
    assert tags["musicbrainzalbumid"] == "mb-album-c3" and tags["size"] == 1001
    assert tags["year"] == 1999 and tags["releasedate"] == "1999-05-01"
    assert metadata.song_tags(song("t1", ProductionYear=1))["year"] == 0
    assert (
        metadata.hash_time(base).endswith("Z") and len(metadata.hash_time(base)) == 20
    )
    assert metadata.hash_time(base) != metadata.hash_time(
        metadata.tag_hash(song("t1", Name="Other"), album())
    )
    # Played with no date: the day the server first saw the song stands in.
    assert metadata.details(item, "http://s", "k", LIB) == {
        "playcount": 3,
        "lastplayed": metadata._timestamp("2023-11-15T19:18:34.08Z"),
    }
    assert metadata.details(song("t1"), "http://s", "k", LIB) == {"playcount": 0}
    tag = Mock()
    li = Mock()
    li.getMusicInfoTag.return_value = tag
    del tag.setLoaded
    monkeypatch.setattr(metadata.xbmcgui, "ListItem", lambda *a, **k: li)
    metadata.song_listitem(item, album(), features=ALL)
    li.setInfo.assert_called_once_with("music", {"size": "1001"})
    li.setDateTime.assert_called_once_with(metadata.hash_time(base))
    # When the server first saw it, which Kodi 23 keeps (kontell/xbmc #13);
    # not a tag, so a corrected date moves no directory's hash.
    tag.setDateAdded.assert_called_once_with(
        metadata._timestamp("2023-11-15T19:18:34.08Z")
    )
    assert (
        metadata.tag_hash(dict(item, DateCreated="2020-01-01T00:00:00Z"), album())
        == base
    )
    tag.setAlbumArtist.assert_called_once_with("Band")
    tag.setMusicBrainzAlbumID.assert_called_once_with("mb-album-c3")
    assert not tag.setPlayCount.called
    # The compaction keeps the size and drops the streams.
    compacted = metadata.compact(
        song("t1", MediaSources=[{"Size": 5, "MediaStreams": [{"Type": "Audio"}]}])
    )
    assert compacted["MediaSources"] == [{"Size": 5}]
    assert "MediaStreams" not in compacted


def test_album_and_artist_identity_lookups(store, backend, kodi, monkeypatch):
    """The Jellyfin actions menu on an album or an artist row reaches the
    one the pass acknowledged against the row."""
    from kofin.service import libraryclaim
    from kofin.sync.backends.api import identity

    monkeypatch.setattr(identity, "current_store", lambda: store)
    store.publish(
        album_bundle(songs=2) + album_bundle(ALBUM2, ARTIST2, songs=1, prefix="u"),
        library=LIB,
    )
    backend.reconcile()
    albumid = store.mapping(ALBUM).kodi_id
    artistid = store.mapping(ARTIST).kodi_id
    assert identity.mapped_item(albumid, "album") == ALBUM
    assert libraryclaim.mapped_jellyfin_id(albumid, "album") == ALBUM
    assert identity.mapped_item(store.mapping(ALBUM2).kodi_id, "album") == ALBUM2
    assert identity.mapped_item(artistid, "artist") == ARTIST
    assert identity.mapped_item(store.mapping(ARTIST2).kodi_id, "artist") == ARTIST2
    kodi.artists[artistid].update(artist="Someone else", label="Someone else")
    assert identity.mapped_item(artistid, "artist") is None
    store.publish([], removed=[ALBUM])
    assert identity.mapped_item(albumid, "album") is None


def test_an_album_row_stands_for_the_album_most_of_whose_songs_it_holds(
    store, backend, kodi, monkeypatch
):
    """A song tagged with another album's title is filed on that album's
    row (no MusicBrainz id to keep it home). The row still stands for the
    album most of whose songs it holds, the one whose art the pass writes
    there (Applier.album_owner), not the first album with a song on it."""
    from kofin.sync.backends.api import identity

    monkeypatch.setattr(identity, "current_store", lambda: store)
    store.publish(
        [
            artist(),
            album(ALBUM, ProviderIds={}),
            song("t1", ALBUM, 1),
            song("t2", ALBUM, 2),
            song("t3", ALBUM, 3, Album="Other"),
            album(ALBUM2, name="Other", ProviderIds={}),
            song("u1", ALBUM2, 1, Album="Other"),
        ],
        library=LIB,
    )
    backend.reconcile()
    rows = {r["title"]: r["albumid"] for r in kodi.albums.values()}
    assert {
        r["album"] for r in kodi.songs.values() if r["albumid"] == rows["Other"]
    } == {"Other"}
    assert sorted(
        song_id_of(r["file"])
        for r in kodi.songs.values()
        if r["albumid"] == rows["Other"]
    ) == ["t3", "u1"]
    assert store.mapping(ALBUM2).kodi_id == rows["Other"]
    assert identity.mapped_item(rows["Other"], "album") == ALBUM2
    assert identity.mapped_item(rows["Record"], "album") == ALBUM


def test_song_identity_lookups_use_the_url(store, backend, kodi, monkeypatch):
    from kofin.service import libraryclaim
    from kofin.sync.backends.api import identity

    monkeypatch.setattr(identity, "current_store", lambda: store)
    store.publish(album_bundle(songs=2), library=LIB)
    backend.reconcile()
    songid = store.mapping("tc31").kodi_id
    assert identity.mapped_item(songid, "song") == "tc31"
    assert identity.mapped_item(songid, "movie") is None
    assert identity.native_id_for("tc31", "song") == songid
    assert libraryclaim.mapped_jellyfin_id(songid, "song") == "tc31"
    assert identity.library_url(ALBUM) is None
    kodi.songs[songid]["file"] = "/foreign.flac"
    assert identity.mapped_item(songid, "song") is None
    # The fallback finds the row through its directory, not the library.
    kodi.songs[songid]["file"] = paths.playback_url(
        store.namespace, "Audio", LIB, "tc31", ALBUM, "flac"
    )
    kodi.calls.clear()
    assert identity.native_id_for("tc31", "song") == songid
    directory_reads = [
        p
        for p in methods(kodi, "AudioLibrary.GetSongs")
        if p.get("filter", {}).get("value", "").endswith(ALBUM + "/")
    ]
    assert not directory_reads or len(directory_reads) == 1


def test_a_song_filed_with_a_whole_date_for_its_year_is_filed_again(
    store, backend, kodi, monkeypatch
):
    """Nothing pending names a song an earlier build acknowledged: what its
    payload comes to now is the serializer's number to say."""
    items = album_bundle(songs=1)
    items[2].update(ProductionYear=20180915, PremiereDate=None)
    with monkeypatch.context() as earlier:
        earlier.setattr(metadata, "release_year", lambda item: item["ProductionYear"])
        earlier.setattr(metadata, "SERIALIZER", metadata.SERIALIZER - 1)
        store.publish(items, library=LIB)
        backend.reconcile()
    assert [row["year"] for row in kodi.songs.values()] == [20180915]
    assert not store.pending()
    backend.reconcile()
    assert [row["year"] for row in kodi.songs.values()] == [2018]


def test_music_enumeration_lists_three_kinds_with_light_fields(store, monkeypatch):
    from kofin.sync.backends.api.pace import MUSIC
    from tests.unit.apifixtures import Server, worker

    items = album_bundle(songs=2)
    server = Server(
        {LIB: items},
        views=[{"Id": LIB, "CollectionType": "music", "Name": "Tunes"}],
    )
    seen = []
    original = server.items

    def spy(params, paced=False):
        seen.append(params)
        return original(params)

    server.items = spy
    w = worker(store, server, [LIB], monkeypatch)
    w.full_sync()
    records = store.records(pinned=False)
    assert {r.kind for r in records.values()} == {"MusicArtist", "MusicAlbum", "Audio"}
    assert records["tc31"].parent_id == ALBUM
    music_pages = [p for p in seen if p.get("IncludeItemTypes") == "Audio"]
    assert music_pages and "RecursiveItemCount" not in music_pages[0]["Fields"]
    assert music_pages[0]["Limit"] == MUSIC.first
    # A changed song is placed through its album when the feed says nothing.
    server.libraries[LIB][2]["Name"] = "Fresh"
    store.set_watermark(watermark="x", enumerated=1.0)
    w.command("changed", ["tc31"])
    assert store.records(pinned=False)["tc31"].item["Name"] == "Fresh"


def test_music_patches_run_under_a_held_scanner(store, backend, kodi):
    """Every song written is announced, and the home widgets re-query the
    library on each announcement unless the music scanner is busy; so the
    pass holds the scanner for the burst and lets go at the end."""
    items = album_bundle(songs=3)
    for item in items[2:]:
        item["UserData"] = {"Played": True, "PlayCount": 2}
    store.publish(items, library=LIB)
    backend.reconcile()
    calls = [(m, p) for m, p in kodi.calls if m.startswith("AudioLibrary.S")]
    hold = paths.hold_dir(store.namespace, "music")
    first_patch = next(i for i, (m, _) in enumerate(calls) if m.endswith("SongDetails"))
    taken = [i for i, (m, p) in enumerate(calls) if p.get("directory") == hold]
    assert taken and taken[0] < first_patch
    assert kodi.hold_tokens == ["music"]
    assert not kodi.holding
    assert not store.pending()
    # A pass with nothing to write takes no hold.
    kodi.calls.clear()
    kodi.hold_tokens.clear()
    store.invalidate(["tc31"])
    backend.reconcile()
    assert not kodi.hold_tokens


def test_a_burst_of_setters_takes_its_own_callbacks_off_kodis_queue(
    store, backend, kodi
):
    """Every setter announces its row, and Kodi queues a callback on the
    pass's own Monitor for each: the pass waits on the Monitor after every
    batch it sends, the only thing that takes them off again, and never
    with the zero timeout that Kodi reads as "until shutdown"."""
    waits = []

    def wait(seconds):
        waits.append((seconds, len(methods(kodi, "AudioLibrary.SetSongDetails"))))
        return False

    backend.monitor.waitForAbort = wait
    items = [artist(), album()]
    for number in range(1, 61):
        items.append(
            song(
                "t%02d" % number,
                ALBUM,
                number,
                UserData={"Played": True, "PlayCount": number},
            )
        )
    store.publish(items, library=LIB)
    backend.reconcile()
    assert not store.pending()
    assert all(seconds > 0 for seconds, _ in waits)
    # Once after each of the three song batches (25, 25, 10), at the least.
    assert {25, 50, 60} <= {sent for _, sent in waits}


def test_provider_hold_listing_waits_for_the_token_and_lists_nothing(
    store, monkeypatch
):
    from kofin.plugin.router import Request
    from kofin.sync.backends.api import provider

    rendered = []
    ended = []
    monkeypatch.setattr(
        provider.xbmcplugin,
        "addDirectoryItems",
        lambda h, entries, n: rendered.append(list(entries)),
    )
    monkeypatch.setattr(provider.xbmcplugin, "setContent", lambda h, c: None)
    monkeypatch.setattr(
        provider.xbmcplugin, "endOfDirectory", lambda h, **k: ended.append(k)
    )
    polls = {"n": 0}

    def token(scanner):
        polls["n"] += 1
        return "music:abc" if polls["n"] < 4 else ""

    monkeypatch.setattr(provider.state, "native_hold", token)
    monkeypatch.setattr(
        provider.xbmc,
        "Monitor",
        lambda: type("M", (), {"waitForAbort": lambda s, t: False})(),
    )
    provider.serve(Request(paths.hold_dir(store.namespace, "music"), 1, {}))
    assert polls["n"] == 4
    assert rendered[-1] == [] and ended[-1]["succeeded"] is True
    assert paths.parse(paths.hold_dir(store.namespace, "music")).hold == "music"


def test_a_directory_the_scanner_skips_is_salted_until_it_imports(
    store, backend, kodi, monkeypatch
):
    """A scan stopped before its songs were written leaves Kodi a directory
    hash with no rows, and every later scan skips the directory "due to no
    change". A by-name scan that leaves the songs missing bumps the
    directory's salt, which moves every listed date and the folder's label,
    so the next scan sees a change."""
    from kofin.sync.backends.api import metadata

    items = album_bundle(songs=2)
    store.publish(items, library=LIB)
    album = next(i for i in items if i["Type"] == "MusicAlbum")
    folder = album["Id"]
    song = next(i for i in items if i["Type"] == "Audio")
    skipped = kodi._scan_folder
    monkeypatch.setattr(kodi, "_scan_folder", lambda library, folder: None)
    # The album is planned first and has no row either; the salt is the
    # song's failure.
    with pytest.raises(RuntimeError, match="remain pending"):
        backend.reconcile()
    failure = store.state(song["Id"]).error
    assert "directory salted" in failure
    assert store.salt(folder) == 1
    # The same failure says the same, which is what its retry waits by.
    with pytest.raises(RuntimeError, match="remain pending"):
        backend.reconcile()
    assert store.state(song["Id"]).error == failure and store.salt(folder) == 2
    assert metadata.folder_label(album, folder, 1).endswith(" 1")
    assert metadata.folder_label(album, folder, 0).endswith(folder)
    tags = metadata.song_tags(song, album)
    assert metadata.hash_time(metadata._token([tags, 1])) != metadata.hash_time(
        metadata._token(tags)
    )
    monkeypatch.setattr(kodi, "_scan_folder", skipped)
    backend.reconcile()
    assert not store.pending()
    assert store.salt(folder) == 2


def test_applied_songs_a_half_failed_relisting_removed_are_found_after_the_scan(
    store, backend, kodi
):
    """One song's tags move, the re-listing fails after its row, and Kodi,
    which removes every song on the path first, keeps that one. The other
    two were acknowledged long ago and nothing pending names them: the pass
    compares what it acknowledged with what the scan left and puts them
    back, and the next pass re-lists the directory."""
    store.publish(album_bundle(songs=3), library=LIB)
    backend.reconcile()
    directory = paths.music_dir(store.namespace, LIB, ALBUM)
    store.publish([song("tc31", number=1, Name="Renamed")])
    kodi.listings[directory] = kodi._listing(LIB, ALBUM)[:1]
    assert backend.reconcile() == 2
    assert set(owned_songs(kodi)) == {"tc31"}
    assert len(store.pending()) == 2
    del kodi.listings[directory]
    kodi.music_scanned.clear()
    kodi.music_folders.clear()
    assert backend.reconcile() == 0
    assert kodi.music_folders == [ALBUM]
    assert set(owned_songs(kodi)) == {"tc31", "tc32", "tc33"}
    assert not store.pending()


def test_an_album_change_retags_its_songs_without_a_song_payload_change(
    store, backend, kodi
):
    """A song's tags take the album's artists and MusicBrainz ids, which its
    own payload hash never sees; the album's change has to reach them."""
    store.publish(album_bundle(songs=2), library=LIB)
    backend.reconcile()
    before = store.mapping("tc31").applied["tag"]
    kodi.music_scanned.clear()
    kodi.music_folders.clear()
    store.publish([album(ProviderIds={"MusicBrainzAlbum": "mb-album-moved"})])
    backend.reconcile()
    assert kodi.music_folders == [ALBUM]
    assert store.mapping("tc31").applied["tag"] != before
    assert store.mapping("tc31").applied["tag"] == metadata.tag_hash(
        store.records(item_ids=["tc31"])["tc31"].item,
        store.records(item_ids=[ALBUM])[ALBUM].item,
    )
    assert not store.pending()
    # An album change that moves no tag scans nothing.
    kodi.music_scanned.clear()
    kodi.music_folders.clear()
    store.publish(
        [album(ProviderIds={"MusicBrainzAlbum": "mb-album-moved"}, Overview="x")]
    )
    backend.reconcile()
    assert kodi.music_scanned == [] and not store.pending()


def test_an_album_whose_library_was_not_planned_stays_pending(
    store, backend, kodi, monkeypatch
):
    """The album's songs are compared with it only while it is pending: one
    acknowledged while its library's directories could not be planned would
    leave its songs with the old tags."""
    from kofin.sync.backends.api import musicpass

    store.publish(album_bundle(songs=2), library=LIB)
    backend.reconcile()
    before = store.mapping("tc31").applied["tag"]
    directories = musicpass.MusicPass.directories

    def unplanned(self, upserts, library, entries):
        raise RuntimeError("planning failed")

    monkeypatch.setattr(musicpass.MusicPass, "directories", unplanned)
    kodi.calls.clear()
    kodi.music_folders.clear()
    store.publish([album(ProviderIds={"MusicBrainzAlbum": "mb-album-moved"})])
    with pytest.raises(RuntimeError, match="planning failed"):
        backend.reconcile()
    assert store.state(ALBUM).status == "pending"
    assert not methods(kodi, "AudioLibrary.SetAlbumDetails")
    monkeypatch.setattr(musicpass.MusicPass, "directories", directories)
    backend.reconcile()
    assert kodi.music_folders == [ALBUM]
    assert store.mapping("tc31").applied["tag"] != before
    assert not store.pending()


def test_music_folder_waits_for_a_proven_listing(store, monkeypatch):
    """A failed or partial fallback is the directory deleted, so the listing
    waits until the store or a complete readback answers, and at shutdown
    hands Kodi nothing at all."""
    from kofin.core import kodirpc
    from kofin.plugin.router import Request
    from kofin.sync.backends.api import provider

    store.publish(album_bundle(songs=2), library=LIB)
    rendered, ended, waits = [], [], []
    monkeypatch.setattr(
        provider.xbmcplugin,
        "addDirectoryItems",
        lambda h, entries, n: rendered.append(list(entries)),
    )
    monkeypatch.setattr(provider.xbmcplugin, "setContent", lambda h, c: None)
    monkeypatch.setattr(
        provider.xbmcplugin, "endOfDirectory", lambda h, **k: ended.append(k)
    )
    monkeypatch.setattr(
        provider.Store,
        "records",
        lambda *a, **k: (_ for _ in ()).throw(OSError("locked")),
    )
    kept = {
        "file": paths.playback_url(
            store.namespace, "Audio", LIB, "tc31", ALBUM, "flac"
        ),
        "title": "Kept",
    }
    replies = [
        kodirpc.FAILED,
        # A partial readback: a total of one with no row in the page.
        {"songs": [], "limits": {"total": 1}},
        {"songs": [kept], "limits": {"total": 1}},
    ]
    monkeypatch.setattr(provider.kodirpc, "call", lambda m, p=None: replies.pop(0))

    def wait(seconds):
        waits.append(seconds)
        assert len(waits) < 10, "the listing never settled"
        return False

    monkeypatch.setattr(provider, "_wait", wait)
    provider.serve(Request(paths.music_dir(store.namespace, LIB, ALBUM), 1, {}))
    assert len(waits) == 2
    assert [e[0] for e in rendered[-1]] == [kept["file"]]
    assert ended[-1]["succeeded"] is True
    # Shutdown while nothing has answered: no listing, not an empty one.
    rendered.clear()
    ended.clear()
    monkeypatch.setattr(provider.kodirpc, "call", lambda m, p=None: None)
    monkeypatch.setattr(provider, "_wait", lambda s: True)
    provider.serve(Request(paths.music_dir(store.namespace, LIB, ALBUM), 1, {}))
    assert rendered == [] and ended == []


def test_the_provider_records_the_planned_listings_it_hands_over(store, monkeypatch):
    """The pass's word that Kodi read a directory: recorded before the
    catalogue's listing is handed over, for a directory the plan names, and
    never for Kodi's own rows listed back."""
    from kofin.plugin.router import Request
    from kofin.sync.backends.api import provider

    store.publish(
        album_bundle(songs=2) + album_bundle(ALBUM2, ARTIST2, 1, "u"), library=LIB
    )
    handed = []
    monkeypatch.setattr(
        provider.xbmcplugin,
        "addDirectoryItems",
        lambda h, entries, n: handed.append(store.listed(LIB)),
    )
    monkeypatch.setattr(provider.xbmcplugin, "setContent", lambda h, c: None)
    monkeypatch.setattr(provider.xbmcplugin, "endOfDirectory", lambda h, **k: None)
    store.plan_walk(LIB, [(ALBUM, "a")])
    for folder in (ALBUM, ALBUM2):
        provider.serve(Request(paths.music_dir(store.namespace, LIB, folder), 1, {}))
    assert handed == [{ALBUM}, {ALBUM}]
    # A new plan has had nothing listed.
    store.plan_walk(LIB, [(ALBUM2, "b")])
    assert store.listed(LIB) == set()
    monkeypatch.setattr(
        provider.Store,
        "records",
        lambda *a, **k: (_ for _ in ()).throw(OSError("locked")),
    )
    kept = {
        "file": paths.playback_url(store.namespace, "Audio", LIB, "ud41", ALBUM2),
        "title": "Kept",
    }
    monkeypatch.setattr(
        provider.kodirpc,
        "call",
        lambda m, p=None: {"songs": [kept], "limits": {"total": 1}},
    )
    provider.serve(Request(paths.music_dir(store.namespace, LIB, ALBUM2), 1, {}))
    assert handed[-1] == set()


def test_container_of_takes_the_first_name_kodi_knows():
    assert paths.container_of({"Container": "mov,mp4,m4a,3gp,3g2,mj2"}) == "mp4"
    assert paths.container_of({"MediaSources": [{"Container": "FLAC"}]}) == "flac"
    assert paths.container_of({"Container": "ra"}) == paths.FALLBACK_CONTAINER


def test_a_small_pass_without_movies_binds_stamps_and_trims_nothing(
    store, backend, kodi, monkeypatch
):
    """Only a pass that filed movies can leave a movie folder unbound, the
    feature stamp is written when it moved, and a small pass frees too
    little to collect for; a pass that read a library whole still does."""
    from kofin.core import memory
    from kofin.sync.backends.api.native import Native
    from kofin.sync.backends.api.store import Store

    # Two albums: a scan of one is not a scan of every directory.
    store.publish(
        album_bundle(songs=2) + album_bundle(ALBUM2, ARTIST2, 2, "u"), library=LIB
    )
    backend.reconcile()
    bound, stamped, released = [], [], []
    monkeypatch.setattr(Native, "bind_movie_folders", lambda self: bound.append(1))
    remember = Store.remember_features
    monkeypatch.setattr(
        Store,
        "remember_features",
        lambda self, *args: stamped.append(1) or remember(self, *args),
    )
    monkeypatch.setattr(memory, "release", lambda: released.append(1) or True)
    store.publish([song("tc31", ALBUM, 1, UserData={"Played": True, "PlayCount": 2})])
    backend.reconcile()
    assert (bound, stamped, released) == ([], [], [])
    backend.music_checked.clear()
    backend.music_sweep = True
    store.publish([song("tc31", ALBUM, 1, UserData={"Played": True, "PlayCount": 3})])
    backend.reconcile()
    assert (bound, stamped, released) == ([], [], [1])
    # A scan reads every album payload of the library.
    store.publish([song("tc31", ALBUM, 1, Name="Renamed")])
    backend.reconcile()
    assert released == [1, 1]
    store.publish([movie()], library=LIB2)
    backend.reconcile()
    assert bound == [1]


def test_a_pass_waits_for_a_change_to_settle_and_no_longer_than_the_cap(
    store, monkeypatch
):
    """An edit's re-read and the server's echo of it land a moment apart:
    the pass starts once nothing has been published for PASS_SETTLE and no
    event waits in the queue, or at PASS_SETTLE_MAX after the work appeared,
    whichever comes first."""
    from types import SimpleNamespace

    from kofin.sync.backends.api import library
    from tests.unit.apifixtures import Server, worker

    w = worker(store, Server({LIB: []}), [LIB], monkeypatch)
    monkeypatch.setattr(library, "PASS_SETTLE", 1.0)
    clock = [100.0]
    monkeypatch.setattr(library.time, "monotonic", lambda: clock[0])
    passes = []
    native = SimpleNamespace(
        music_checked=set(), reconcile=lambda repair=False: passes.append(clock[0])
    )
    monkeypatch.setattr(w, "_status", lambda *a: None)
    monkeypatch.setattr(w, "_bar", lambda: SimpleNamespace(working=lambda *a: None))
    monkeypatch.setattr(w, "flush_pending_reload", lambda: None)
    monkeypatch.setattr(w.store, "has_pending", lambda: True)
    w._published_at = clock[0]
    w.apply(native)
    clock[0] += 0.6
    w.apply(native)
    assert passes == []
    clock[0] += 0.5
    w.apply(native)
    assert passes == [101.1]
    # An event queued and not read yet holds it too.
    passes.clear()
    clock[0] += 5.0
    w._queue.put(("userdata", []))
    w.apply(native)
    assert passes == []
    w._queue.get_nowait()
    w.apply(native)
    assert len(passes) == 1
    # Published again and again: the cap starts it anyway.
    passes.clear()
    for _ in range(8):
        clock[0] += 0.5
        w._published_at = clock[0]
        w.apply(native)
    assert len(passes) == 1


def test_a_song_the_removals_listing_dropped_is_found_in_a_light_pass(
    store, backend, kodi
):
    """A removal re-lists the directories it shed songs from; when that is
    every directory of the library, a kept song the listing dropped is found
    by the lost-song check even though this pass planned no scan of its own
    (a play count is all it holds)."""
    bundle = album_bundle(songs=2) + album_bundle(ALBUM2, ARTIST2, 2, "u")
    store.publish(bundle, library=LIB)
    backend.reconcile()
    kept = "u%s1" % ALBUM2[:2]
    gone = {"t%s2" % ALBUM[:2], "u%s2" % ALBUM2[:2]}
    listing = [item for item in bundle if item["Id"] not in gone]
    for item in listing:
        if item["Id"] == "t%s1" % ALBUM[:2]:
            item["UserData"] = {"Played": True, "PlayCount": 2}
    directory = paths.music_dir(store.namespace, LIB, ALBUM2)
    kodi.listings[directory] = []
    store.publish(listing, library=LIB)
    backend.reconcile()
    assert kept not in owned_songs(kodi)
    assert kept in {item.item_id for item, _, _ in store.pending()}
    del kodi.listings[directory]
    backend.reconcile()
    assert kept in owned_songs(kodi)


def test_a_scan_that_fails_leaves_the_library_to_be_compared_whole(
    store, backend, kodi, monkeypatch
):
    """The library counts as compared only once its scan and the lost-song
    check after it have run."""
    from kofin.sync.backends.api import musicpass

    store.publish(album_bundle(songs=2), library=LIB)
    backend.reconcile()
    backend.music_checked.clear()
    backend.music_sweep = True

    def scan(self, library, folders, expected=0):
        raise RuntimeError("scan failed")

    monkeypatch.setattr(musicpass.MusicPass, "scan", scan)
    store.publish([song("t%s1" % ALBUM[:2], ALBUM, 1, Name="Renamed")])
    with pytest.raises(RuntimeError, match="scan failed"):
        backend.reconcile()
    assert LIB not in backend.music_checked


def test_a_directory_left_unread_owes_its_own_library_a_compare(
    store, backend, kodi, monkeypatch
):
    """The compare is due for the library a pass left a directory of
    unread, and for no other: a play count elsewhere compares its own
    song."""
    from kofin.sync.backends.api import musicpass
    from kofin.sync.backends.api.store import Store

    store.publish(album_bundle(songs=2), library=LIB)
    store.publish(album_bundle(ALBUM2, ARTIST2, 2, "u"), library=LIB2)
    backend.reconcile()
    assert not backend.music_sweep and not backend.music_owed
    listed = Store.listed
    monkeypatch.setattr(
        Store,
        "listed",
        lambda self, library: set() if library == LIB else listed(self, library),
    )
    store.publish([song("tc31", ALBUM, 1, Name="Renamed")])
    with pytest.raises(RuntimeError):
        backend.reconcile()
    assert backend.music_owed == {LIB}
    monkeypatch.setattr(Store, "listed", listed)
    due = []
    check_due = musicpass.MusicPass.check_due

    def spy(self, library, songs, changed_albums):
        whole = check_due(self, library, songs, changed_albums)
        due.append((library, whole))
        return whole

    monkeypatch.setattr(musicpass.MusicPass, "check_due", spy)
    store.publish([song("ud41", ALBUM2, 1, ARTIST2, UserData={"PlayCount": 3})])
    backend.reconcile()
    assert (LIB2, False) in due and (LIB, True) in due
    assert not store.pending()
    assert not backend.music_owed and LIB in backend.music_checked


def test_a_play_count_pass_reads_no_placement_but_its_own(
    store, backend, kodi, monkeypatch
):
    """The pass reads the placements of what it holds. A sweep compares every
    song and reads every placement; a one-song removal does not.

    The library has a second album, so the removal's scan is not every
    directory: that scan compares the songs it re-listed, and a scan of
    every directory reads every placement.
    """
    from kofin.sync.backends.api.store import Store

    catalogue = album_bundle(songs=3) + album_bundle(ALBUM2, ARTIST2, 1, "u")
    store.publish(catalogue, library=LIB)
    backend.reconcile()
    wholes = []
    entries_at = Store.entries_at
    monkeypatch.setattr(
        Store,
        "entries_at",
        lambda self, generation: wholes.append(generation)
        or entries_at(self, generation),
    )
    singles = []
    entries_of = Store.entries_of
    monkeypatch.setattr(
        Store,
        "entries_of",
        lambda self, ids, generation: singles.append(sorted(ids))
        or entries_of(self, ids, generation),
    )
    tc31 = "t%s1" % ALBUM[:2]
    store.publish([song(tc31, ALBUM, 1, UserData={"Played": True, "PlayCount": 2})])
    backend.reconcile()
    assert owned_songs(kodi)[tc31]["playcount"] == 2
    assert wholes == [] and singles == [[tc31]]
    # A sweep compares every song and reads every placement at once.
    backend.music_checked.clear()
    backend.music_sweep = True
    singles.clear()
    store.publish([song(tc31, ALBUM, 1, UserData={"Played": True, "PlayCount": 3})])
    backend.reconcile()
    assert len(wholes) == 1 and singles == [[tc31]]
    wholes.clear()
    listing = [i for i in catalogue if i["Id"] != "t%s3" % ALBUM[:2]]
    store.publish(listing, library=LIB)
    backend.reconcile()
    assert wholes == []


def _music_listings(kodi, store, library=LIB):
    """The calls that list a whole music library's songs, albums or
    artists: a count asks for no property."""
    root = paths.library_dir(store.namespace, library, "music")
    whole = {"field": "path", "operator": "startswith", "value": root}
    return [
        (method, params)
        for method, params in kodi.calls
        if method
        in (
            "AudioLibrary.GetSongs",
            "AudioLibrary.GetAlbums",
            "AudioLibrary.GetArtists",
        )
        and params.get("properties")
        and params.get("filter") == whole
    ]


def test_a_small_album_pass_reads_its_own_album_and_artist(store, backend, kodi):
    """A pass that files an album, or changes one and its artist, reads the
    album's directory, the album row by its id and the artist by its name:
    no listing of the library's songs, albums or artists."""
    store.publish(album_bundle(songs=2), library=LIB)
    backend.reconcile()
    kodi.calls.clear()
    store.publish(album_bundle(ALBUM2, ARTIST2, 2, "u"), membership=LIB)
    backend.reconcile()
    assert not store.pending()
    assert set(owned_songs(kodi)) == {"tc31", "tc32", "ud41", "ud42"}
    assert _music_listings(kodi, store) == []
    kodi.calls.clear()
    store.publish(
        [
            album(ALBUM2, ARTIST2, Overview="New notes"),
            artist(ARTIST2, "Act " + ARTIST2[:2], Overview="New biography"),
        ]
    )
    backend.reconcile()
    assert not store.pending()
    assert _music_listings(kodi, store) == []
    albums = {r["albumid"]: r for r in kodi.albums.values()}
    assert albums[store.mapping(ALBUM2).kodi_id]["description"] == "New notes"
    artists = {r["artistid"]: r for r in kodi.artists.values()}
    assert artists[store.mapping(ARTIST2).kodi_id]["description"] == "New biography"
    assert methods(kodi, "AudioLibrary.GetAlbumDetails")
    assert methods(kodi, "AudioLibrary.GetArtists")


def test_an_artist_kodi_names_otherwise_is_found_in_the_listing(store, backend, kodi):
    """Kodi's "is" folds ASCII case only: an artist named outside ASCII is
    looked up in the library's listing, where names compare casefolded."""
    store.publish(album_bundle(songs=1), library=LIB)
    backend.reconcile()
    row = next(iter(kodi.artists.values()))

    def kodi_names(name):
        row["artist"] = row["label"] = name
        for song_row in kodi.songs.values():
            song_row["artist"] = song_row["albumartist"] = [name]

    for kodis, ours, listed in (("BAND", "Band", False), ("BÄND", "Bänd", True)):
        kodi_names(kodis)
        kodi.calls.clear()
        store.publish([artist(ARTIST, ours, Overview="Bio of " + ours)])
        backend.reconcile()
        assert not store.pending()
        assert row["description"] == "Bio of " + ours
        assert bool(_music_listings(kodi, store)) is listed


# -- songs Kodi lacks of a directory it has rows of ---------------------------


def grown(store, backend, kodi, mbid="mb-album"):
    """An album of ten, the newest rows in Kodi, that the server then adds
    three songs to: titled and numbered before them, so that Kodi files them
    first whichever of the two it orders an album by."""
    items = album_bundle(songs=0, ProviderIds={"MusicBrainzAlbum": mbid})
    items += [song("m%d" % n, number=n, Name="M %d" % n) for n in range(10, 20)]
    store.publish(items, library=LIB)
    backend.reconcile()
    before = {i: row["songid"] for i, row in owned_songs(kodi).items()}
    kodi.music_scanned.clear()
    kodi.music_folders.clear()
    items += [song("a%d" % n, number=n, Name="A %d" % n) for n in range(1, 4)]
    store.publish(items, library=LIB)
    return before


@pytest.mark.parametrize("mbid", ["mb-album", ""])
def test_songs_added_to_the_newest_album_cost_no_other_its_row(
    store, backend, kodi, mbid
):
    """Kodi removes a directory's songs before it files its listing and
    numbers a new song from the highest id left, which here is an id one of
    the removed songs is about to be filed under again. The new songs are
    added first, apart, while every other has its row."""
    before = grown(store, backend, kodi, mbid)
    assert backend.reconcile() == 0
    after = {i: row["songid"] for i, row in owned_songs(kodi).items()}
    assert kodi.dropped == []
    assert {i: after[i] for i in before} == before
    assert sorted(after[i] for i in after if i not in before) == [11, 12, 13]
    assert not store.pending()
    # Two scans: the directory is listed in full, as it always was, once the
    # part has added to it.
    part = paths.music_part(store.namespace, LIB, 0)
    assert kodi.music_scanned == [part, part]
    assert kodi.music_missing == [ALBUM] and kodi.music_folders == [ALBUM]
    assert all(store.mapping(i).kodi_id == songid for i, songid in after.items())


@pytest.mark.parametrize("mbid", ["mb-album", ""])
def test_a_listing_that_adds_songs_itself_can_cost_others_their_rows(
    store, backend, kodi, mbid, monkeypatch
):
    """What the two scans are for, and that the stand-in has the rule."""
    from kofin.sync.backends.api import musicpass

    grown(store, backend, kodi, mbid)
    monkeypatch.setattr(musicpass.MusicPass, "_short", lambda *a: set())
    assert backend.reconcile() == 3
    assert len(kodi.dropped) == 3 and len(kodi.songs) == 10
    assert {i.item_id for i, _, _ in store.pending()} == {
        song_id_of(url) for url in kodi.dropped
    }


def test_songs_a_scan_lost_are_put_back_without_losing_others(store, backend, kodi):
    """Kodi remembers the listing that lost them, so the directory is salted
    for the listing in full to be read, in the pass that puts them back."""
    grown(store, backend, kodi)
    backend.reconcile()
    before = {i: row["songid"] for i, row in owned_songs(kodi).items()}
    for item_id in ("m10", "m15"):
        del kodi.songs[before[item_id]]
    salted = store.salt(ALBUM)
    store.invalidate(["m10", "m15"])
    kodi.music_missing.clear()
    kodi.music_folders.clear()
    assert backend.reconcile() == 0
    after = {i: row["songid"] for i, row in owned_songs(kodi).items()}
    assert set(after) == set(before) and kodi.dropped == []
    assert all(after[i] == before[i] for i in before if i not in ("m10", "m15"))
    assert min(after["m10"], after["m15"]) > max(before.values())
    assert kodi.music_missing == [ALBUM] and kodi.music_folders == [ALBUM]
    assert store.salt(ALBUM) == salted + 1
    assert not store.pending()


def test_a_renamed_file_is_added_before_its_old_row_is_listed_away(
    store, backend, kodi
):
    """The server gives a renamed file a new id: one song leaves the
    directory and another joins it in one publish, and the removal's own
    scan is the one that lists it."""
    items = album_bundle(songs=0)
    items += [song("m%d" % n, number=n, Name="M %d" % n) for n in range(10, 14)]
    store.publish(items, library=LIB)
    backend.reconcile()
    before = {i: row["songid"] for i, row in owned_songs(kodi).items()}
    kodi.music_missing.clear()
    renamed = [i for i in items if i["Id"] != "m11"]
    renamed.append(
        song("b1", number=11, Name="A 11", ProviderIds=items[3]["ProviderIds"])
    )
    renamed.append(song("b2", number=1, Name="A 1"))
    store.publish(renamed, library=LIB)
    assert backend.reconcile() == 0
    after = {i: row["songid"] for i, row in owned_songs(kodi).items()}
    assert kodi.dropped == [] and set(after) == {"m10", "m12", "m13", "b1", "b2"}
    # The same recording on the same disc and track is the old row renamed.
    assert after["b1"] == before["m11"]
    assert {i: after[i] for i in ("m10", "m12", "m13")} == {
        i: before[i] for i in ("m10", "m12", "m13")
    }
    assert kodi.music_missing == [ALBUM]
    assert not store.pending() and store.state("m11").status == "applied"


def test_the_row_of_a_song_that_leaves_is_not_one_outside_the_directory(
    store, backend, kodi
):
    """It holds the highest id Kodi has and goes with the directory's own
    listing, where a new song would then be numbered."""
    items = album_bundle(songs=0)
    items += [song("m%d" % n, number=n, Name="M %d" % n) for n in range(10, 14)]
    store.publish(items, library=LIB)
    backend.reconcile()
    before = {i: row["songid"] for i, row in owned_songs(kodi).items()}
    assert max(before, key=lambda i: before[i]) == "m13"
    kodi.music_missing.clear()
    items = [i for i in items if i["Id"] != "m13"]
    items.append(song("b1", number=13, Name="A 13"))
    store.publish(items, library=LIB)
    assert backend.reconcile() == 0
    after = {i: row["songid"] for i, row in owned_songs(kodi).items()}
    assert kodi.music_missing == [ALBUM] and kodi.dropped == []
    assert set(after) == {"m10", "m11", "m12", "b1"}
    assert {i: after[i] for i in ("m10", "m11", "m12")} == {
        i: before[i] for i in ("m10", "m11", "m12")
    }
    assert not store.pending()


def test_a_new_album_and_a_directory_with_every_song_are_scanned_once(
    store, backend, kodi
):
    """Nothing is asked of Kodi apart for a directory that has no row, or
    lacks none of its songs."""
    store.publish(album_bundle(songs=3), library=LIB)
    backend.reconcile()
    assert len(kodi.music_scanned) == 1 and kodi.music_missing == []
    store.publish([song("tc31", number=1, Name="Renamed")])
    backend.reconcile()
    assert len(kodi.music_scanned) == 2 and kodi.music_missing == []
    store.publish([], removed=["tc33"])
    backend.reconcile()
    assert len(kodi.music_scanned) == 3 and kodi.music_missing == []
    # Nor for one whose songs have all left.
    store.publish([], removed=["tc31", "tc32", ALBUM, ARTIST])
    backend.reconcile()
    assert kodi.music_missing == [] and not kodi.songs


def test_an_album_that_is_not_the_newest_is_listed_as_it_was(store, backend, kodi):
    """A song outside it has a higher id, so no song Kodi numbers takes one
    of its own: nothing is added apart, and nothing lost."""
    items = album_bundle(songs=3)
    store.publish(items, library=LIB)
    backend.reconcile()
    newer = album_bundle(ALBUM2, ARTIST2, 1, "u")
    store.publish(items + newer, library=LIB)
    backend.reconcile()
    before = {i: row["songid"] for i, row in owned_songs(kodi).items()}
    kodi.music_scanned.clear()
    added = [song("a%d" % n, number=n + 10, Name="A %d" % n) for n in range(3)]
    store.publish(items + newer + added, library=LIB)
    assert backend.reconcile() == 0
    after = {i: row["songid"] for i, row in owned_songs(kodi).items()}
    assert kodi.music_missing == [] and len(kodi.music_scanned) == 1
    assert kodi.dropped == [] and len(after) == 7
    assert {i: after[i] for i in before} == before
    # The newest album is now this one.
    items += added + [song("b1", number=1, ParentIndexNumber=0, Name="0")]
    store.publish(items + newer, library=LIB)
    assert backend.reconcile() == 0
    assert kodi.music_missing == [ALBUM] and kodi.dropped == []
    assert len(kodi.songs) == 8 and not store.pending()


def test_an_album_taken_for_an_older_one_loses_songs_once(store, backend, kodi):
    """Kodi dropped the newer album's rows and nobody has said so: the ids
    they had are still acknowledged, and the songs the listing costs this
    album are put back with those it has, whatever is."""
    items = album_bundle(songs=0)
    items += [song("m%d" % n, number=n, Name="M %d" % n) for n in range(10, 14)]
    newer = album_bundle(ALBUM2, ARTIST2, 1, "u")
    store.publish(items, library=LIB)
    backend.reconcile()
    store.publish(items + newer, library=LIB)
    backend.reconcile()
    del kodi.songs[store.mapping("ud41").kodi_id]
    items.append(song("a1", number=1, Name="A 1"))
    store.publish(items + newer, library=LIB)
    assert backend.reconcile() == 1
    assert kodi.music_missing == [] and len(kodi.dropped) == 1
    assert backend.reconcile() == 0
    assert kodi.music_missing == [ALBUM] and len(kodi.dropped) == 1
    assert len(kodi.songs) == 5 and not store.pending()


def test_the_songs_of_several_directories_are_added_by_one_part(store, backend, kodi):
    items = album_bundle(songs=3) + album_bundle(ALBUM2, ARTIST2, 3, "u")
    store.publish(items, library=LIB)
    backend.reconcile()
    lost = ["tc31", "ud42"]
    for item_id in lost:
        del kodi.songs[store.mapping(item_id).kodi_id]
    store.invalidate(lost)
    kodi.music_scanned.clear()
    kodi.music_folders.clear()
    new = album_bundle("a7" * 16, "b8" * 16, 1, "v")
    store.publish(items + new, library=LIB)
    assert backend.reconcile() == 0
    part = paths.music_part(store.namespace, LIB, 0)
    assert kodi.music_scanned == [part, part]
    assert sorted(kodi.music_missing) == sorted([ALBUM, ALBUM2])
    # The new album is in the second scan alone.
    assert sorted(kodi.music_folders) == sorted([ALBUM, ALBUM2, "a7" * 16])
    assert len(kodi.songs) == 7 and kodi.dropped == []
    assert not store.pending()


def test_songs_without_an_album_join_their_artists_singles_the_same_way(
    store, backend, kodi
):
    items = [artist()] + [song("m%d" % n, None, n) for n in range(10, 14)]
    store.publish(items, library=LIB)
    backend.reconcile()
    before = {i: row["songid"] for i, row in owned_songs(kodi).items()}
    items += [song("a%d" % n, None, n) for n in range(1, 3)]
    store.publish(items, library=LIB)
    assert backend.reconcile() == 0
    after = {i: row["songid"] for i, row in owned_songs(kodi).items()}
    assert kodi.music_missing == [paths.SINGLES + ARTIST] and kodi.dropped == []
    assert len(after) == 6 and {i: after[i] for i in before} == before
    assert not store.pending()


def test_two_songs_of_one_recording_are_left_to_the_listing_in_full(
    store, backend, kodi
):
    """Kodi takes a song it has no row for to be the one it holds of the same
    recording on the album, so the one added would take the other's row."""
    from kofin.sync.backends.api import provider

    same = {"MusicBrainzTrack": "one-recording"}
    items = album_bundle(songs=1)
    items += [song("d1", number=5, ProviderIds=same)]
    store.publish(items, library=LIB)
    backend.reconcile()
    items += [song("d2", number=5, ProviderIds=same), song("tc32", number=2)]
    store.publish(items, library=LIB)
    held = {row["file"] for row in kodi.songs.values()}
    listed = provider.missing_songs(store, store.namespace, LIB, ALBUM, held)
    assert [song_id_of(url) for url, _, _ in listed] == ["tc32"]


def test_a_part_lists_the_songs_kodi_lacks_by_kodis_own_answer(store, monkeypatch):
    from kofin.plugin.router import Request
    from kofin.sync.backends.api import provider, walk

    store.publish(
        album_bundle(songs=3) + album_bundle(ALBUM2, ARTIST2, 2, "u"), library=LIB
    )
    rendered, dates, asked = [], [], []
    monkeypatch.setattr(
        provider.xbmcplugin,
        "addDirectoryItems",
        lambda h, entries, n: rendered.append([(e[0], e[2]) for e in entries]),
    )
    monkeypatch.setattr(provider.xbmcplugin, "setContent", lambda h, c: None)
    monkeypatch.setattr(provider.xbmcplugin, "endOfDirectory", lambda h, **k: None)
    monkeypatch.setattr(
        provider.metadata.xbmcgui.ListItem,
        "setDateTime",
        lambda self, value: dates.append(value),
        raising=False,
    )
    key = store.namespace

    def url(item_id, folder):
        return paths.playback_url(key, "Audio", LIB, item_id, folder, "flac")

    held = {ALBUM: ["tc31", "tc33"], ALBUM2: []}

    def call(method, params=None):
        asked.append((method, params["filter"]["value"]))
        folder = paths.parse(params["filter"]["value"]).folder
        rows = [{"file": url(i, folder)} for i in held[folder]]
        return {"songs": rows, "limits": {"total": len(rows)}}

    monkeypatch.setattr(provider.kodirpc, "call", call)
    rows = walk.rows(store, LIB, [ALBUM, ALBUM2])
    store.plan_walk(LIB, walk.missing(rows, [ALBUM, ALBUM2]))
    part = Request(paths.music_part(key, LIB, 0), 1, {})
    provider.serve(part)
    # Files of the directories they belong to, which are asked about by name.
    assert sorted(rendered[-1]) == sorted(
        [
            (url("tc32", ALBUM), False),
            (url("ud41", ALBUM2), False),
            (url("ud42", ALBUM2), False),
        ]
    )
    assert sorted(asked) == sorted(
        ("AudioLibrary.GetSongs", paths.music_dir(key, LIB, f)) for f in (ALBUM, ALBUM2)
    )
    # Listed again the rows carry other dates: Kodi skips a directory whose
    # hash it holds, and a song can be missing twice.
    first = list(dates)
    dates.clear()
    provider.serve(part)
    assert len(dates) == len(first) and not set(dates) & set(first)
    # What Kodi will not answer for is listed as nothing, and costs the other
    # directories of the part nothing.
    broken = []

    def refuse(method, params=None):
        if ALBUM in params["filter"]["value"]:
            broken.append(method)
            return None
        return call(method, params)

    monkeypatch.setattr(provider.kodirpc, "call", refuse)
    provider.serve(part)
    assert broken and sorted(rendered[-1]) == [
        (url("ud41", ALBUM2), False),
        (url("ud42", ALBUM2), False),
    ]
    # No directory of the plan has been listed for it.
    assert store.listed(LIB) == set()


def test_the_newest_row_is_the_one_under_the_highest_id(store):
    assert store.newest("Audio") == 0
    store.publish(album_bundle(songs=3), library=LIB)
    for item_id, kodi_id in (("tc31", 7), ("tc32", 12), ("tc33", 9)):
        store.remember(item_id, 1, kodi_id, {}, "Audio")
    store.remember(ALBUM, 1, 99, {}, "MusicAlbum")
    assert store.newest("Audio") == 12
    assert store.newest("Episode") == 0


def test_the_members_of_a_directory_are_the_pinned_catalogues(store):
    store.publish(
        album_bundle(songs=2) + album_bundle(ALBUM2, ARTIST2, 1, "u"), library=LIB
    )
    store.pin()
    store.publish([song("tc33", number=3)], membership={"tc33": LIB})
    store.publish([], removed=["tc31"])
    assert store.members("Audio", LIB, [ALBUM, ALBUM2, "0" * 32]) == {
        ALBUM: {"tc31", "tc32"},
        ALBUM2: {"ud41"},
    }
    store.unpin()
    assert store.members("Audio", LIB, [ALBUM]) == {ALBUM: {"tc32", "tc33"}}
    assert store.members("Audio", LIB2, [ALBUM]) == {}
    assert store.members("Audio", LIB, []) == {}


@pytest.mark.parametrize("salted", [True, False])
def test_only_a_song_kodi_had_salts_its_directory(store, backend, kodi, salted):
    """A song that joins moves the listing by itself, and one Kodi held in
    this directory may be in the listing Kodi remembers."""
    store.publish(album_bundle(songs=2), library=LIB)
    backend.reconcile()
    if salted:
        del kodi.songs[store.mapping("tc31").kodi_id]
        store.invalidate(["tc31"])
    else:
        store.publish([song("tc33", number=3)], membership={"tc33": LIB})
    backend.reconcile()
    assert store.salt(ALBUM) == int(salted)
    assert not store.pending() and kodi.music_missing == [ALBUM]
