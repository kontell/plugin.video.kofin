"""Unit tests for one-way music playlist materialization."""

import os
import sys
from types import SimpleNamespace

import pytest

from kofin.sync import playlists
from kofin.core.api import IncompleteListing
from kofin.core.http import HttpError

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


@pytest.fixture(autouse=True)
def addon_media(monkeypatch):
    """Point ``addon_path`` at the checkout, so a refresh copies the icon it
    really ships the way it does in Kodi -- and fails here if that asset ever
    moves."""
    monkeypatch.setattr(playlists.settings, "addon_path", lambda: REPO_ROOT)


class FakeApi:
    """The server's playlists: a listing, each one's items, and each one by
    id, answering 404 for an id it does not have (or ``answers[id]``)."""

    def __init__(self, playlist_list=None, items_by_id=None, answers=None):
        self._playlists = playlist_list or []
        self._items = items_by_id or {}
        self.answers = answers or {}
        self.item_requests = []
        self.asked = []

    def playlists(self):
        return list(self._playlists)

    def item(self, playlist_id):
        self.asked.append(playlist_id)
        if playlist_id in self.answers:
            answer = self.answers[playlist_id]
            if isinstance(answer, Exception):
                raise answer
            return answer
        for playlist in self._playlists:
            if playlist["Id"] == playlist_id:
                return dict(playlist)
        raise HttpError(404, "GET /Items/%s -> 404" % playlist_id)

    def playlist_items(self, playlist_id, start_index=0, limit=100):
        self.item_requests.append((playlist_id, start_index, limit))
        all_items = self._items.get(playlist_id, [])
        page = all_items[start_index : start_index + limit]
        # Some builds over-report the count; the caller must not trust it.
        return {
            "Items": page,
            "TotalRecordCount": len(all_items) + (5 if all_items else 0),
        }


def test_oversized_playlist_never_becomes_a_partial_membership_snapshot():
    class OversizedApi:
        def playlist_items(self, playlist_id, start_index=0, limit=100):
            return {
                "Items": [{"Id": "first", "Type": "Audio"}],
                "TotalRecordCount": playlists.MAX_PLAYLIST_ITEMS + 1,
            }

    with pytest.raises(IncompleteListing, match="exceeds"):
        playlists._iter_playlist_items(OversizedApi(), "large")


@pytest.mark.parametrize(
    "body", [{}, {"Items": [], "TotalRecordCount": 1}, {"Items": [None]}]
)
def test_incomplete_playlist_page_is_not_an_empty_membership(body):
    class Api:
        def playlist_items(self, playlist_id, start_index=0, limit=100):
            return body

    with pytest.raises(IncompleteListing):
        playlists._iter_playlist_items(Api(), "mix")


class FakeMapping:
    def __init__(self, rows):
        # jellyfin_id -> Row-like with media_type, kodi_id
        self._rows = rows

    def get_item_by_id(self, jellyfin_id):
        return self._rows.get(jellyfin_id)


class FakeState:
    def __init__(self):
        self._rows = {}

    def get_playlist_state(self, jellyfin_id):
        return self._rows.get(jellyfin_id)

    def add_playlist_state(self, jellyfin_id, media_type, filename, checksum):
        self._rows[jellyfin_id] = (media_type, filename, checksum)

    def remove_playlist_state(self, jellyfin_id):
        self._rows.pop(jellyfin_id, None)

    def get_playlist_states(self):
        return [
            (jellyfin_id, row[0], row[1], row[2])
            for jellyfin_id, row in self._rows.items()
        ]


def test_safe_filename_keeps_unicode_and_strips_slashes():
    assert playlists.safe_filename("Road Trip") == "Road Trip"
    assert playlists.safe_filename("a/b\\c") == "a_b_c"
    assert playlists.safe_filename("  ") == "playlist"
    assert playlists.safe_filename("Gym: 2024") == "Gym_ 2024"
    assert playlists.safe_filename("Ångström") == "Ångström"


def test_entry_label_matches_kodis_own_format():
    # What Kodi writes saving a library playlist: "01. AC/DC - Jailbreak".
    entry = playlists.Entry("p", "Jailbreak", artist="AC/DC", track=1, duration=280)
    assert playlists.entry_label(entry) == "01. AC/DC - Jailbreak"
    # Degrades a field at a time rather than leaving stray separators.
    assert playlists.entry_label(playlists.Entry("p", "Solo")) == "Solo"
    assert playlists.entry_label(playlists.Entry("p", "Solo", artist="A")) == "A - Solo"
    assert playlists.entry_label(playlists.Entry("p", "", track=3)) == "03."


def test_render_m3u8_states_duration_and_label():
    text = playlists.render_m3u8(
        [
            playlists.Entry("http://s/a", "Song A", artist="A", track=1, duration=200),
            playlists.Entry("http://s/b", "Song B"),
        ]
    )
    assert text.startswith("#EXTM3U\n")
    assert "#EXTINF:200,01. A - Song A\nhttp://s/a\n" in text
    # No duration in the row: the m3u "unknown" value, not a bogus zero.
    assert "#EXTINF:-1,Song B\nhttp://s/b\n" in text


def test_cleanup_removes_folder(tmp_path):
    root = tmp_path / "Kofin"
    root.mkdir()
    (root / "A.m3u8").write_text("#EXTM3U\n", encoding="utf-8")
    removed = playlists.cleanup_managed_playlists(root=str(root))
    assert removed == 1
    assert not root.exists()


# --- which path form a row gets ----------------------------------------------


def test_playlist_side_skips_mixed_and_unknown():
    audio = [{"Type": "Audio"}]
    video = [{"Type": "Movie"}]
    mixed = [{"Type": "Audio"}, {"Type": "Movie"}]
    assert playlists.playlist_side("Audio", audio) == "Audio"
    assert playlists.playlist_side("Video", video) == "Video"
    assert playlists.playlist_side("Audio", mixed) is None
    assert playlists.playlist_side("Unknown", audio) is None
    assert playlists.playlist_side("", audio) is None
    assert playlists.playlist_side("Audio", []) == "Audio"


def test_enabled_kinds_follow_synced_libraries():
    views = [
        SimpleNamespace(view_id="m1", media_type="music"),
        SimpleNamespace(view_id="v1", media_type="movies"),
        SimpleNamespace(view_id="t1", media_type="tvshows"),
    ]
    assert playlists.enabled_kinds(views, {"m1"}) == {"Audio"}
    assert playlists.enabled_kinds(views, {"v1"}) == {"Video"}
    assert playlists.enabled_kinds(views, {"m1", "t1"}) == {"Audio", "Video"}
    assert playlists.enabled_kinds(views, set()) == set()


def test_parse_m3u_skips_headers():
    text = "#EXTM3U\n#EXTINF:1,A\nhttp://a\n#comment\nhttp://b\n"
    assert playlists.parse_m3u_paths(text) == ["http://a", "http://b"]


PLUGIN_DIR = "plugin://plugin.video.kofin/lib/"
PLUGIN_FILE = (
    PLUGIN_DIR + "?filename=Aliens.mkv&id=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    "&dbid=1128&mode=play"
)


def _audio_playlist(name, etag, playlist_id="pl1"):
    return {
        "Id": playlist_id,
        "Name": name,
        "MediaType": "Audio",
        "Etag": etag,
    }


# --- the managed folder's own icon -------------------------------------------


def test_folder_icon_is_not_rewritten_once_it_is_there(tmp_path):
    """It rides the playlist poll, so a rewrite every pass would churn the
    folder's mtime for nothing."""
    root = tmp_path / "Kofin"
    root.mkdir()
    assert playlists.write_folder_icon(str(root)) is True
    stamped = (root / playlists.FOLDER_ICON).stat().st_mtime_ns

    assert playlists.write_folder_icon(str(root)) is False
    assert (root / playlists.FOLDER_ICON).stat().st_mtime_ns == stamped


def test_folder_icon_is_replaced_when_the_shipped_one_changes(tmp_path):
    root = tmp_path / "Kofin"
    root.mkdir()
    (root / playlists.FOLDER_ICON).write_bytes(b"stale")

    assert playlists.write_folder_icon(str(root)) is True
    assert (root / playlists.FOLDER_ICON).read_bytes()[:4] == b"\x89PNG"


def test_cleanup_takes_the_icon_with_the_folder(tmp_path):
    root = tmp_path / "Kofin"
    root.mkdir()
    playlists.write_folder_icon(str(root))
    (root / "A.m3u8").write_text("#EXTM3U\n", encoding="utf-8")

    assert playlists.cleanup_managed_playlists(root=str(root)) == 2
    assert not root.exists()


# -- the Downloaded-music view -------------------------------------------------


def test_cleanup_without_the_view_still_takes_everything(tmp_path):
    root = tmp_path / "Kofin"
    root.mkdir()
    (root / "A.m3u8").write_text("#EXTM3U\n", encoding="utf-8")
    (root / playlists.FOLDER_ICON).write_bytes(b"png")
    assert playlists.cleanup_managed_playlists(root=str(root)) == 2
    assert not root.exists()


def test_the_downloaded_music_list_keeps_its_name_and_survives_the_cleanup(tmp_path):
    """The Downloaded-music list sits beside the server's playlists: a server
    playlist of the same title takes "(2)", even one that held the name
    before, and the cleanup and the prune leave it."""
    from kofin.sync import playlists as pl

    assert (
        pl.assign_playlist_filename(
            "Downloaded music", set(pl.RESERVED_STEMS), "Downloaded music.m3u8"
        )
        == "Downloaded music (2).m3u8"
    )
    root = tmp_path / "Kofin"
    root.mkdir()
    (root / pl.DOWNLOADED_MUSIC_M3U8).write_text("#EXTM3U\n")
    (root / "Mix.m3u8").write_text("#EXTM3U\n")
    assert "downloaded music" in pl._m3u8_stems(str(root))
    pl.cleanup_managed_playlists(str(root))
    assert sorted(p.name for p in root.iterdir()) == [pl.DOWNLOADED_MUSIC_M3U8]


# --- the entries come from a resolver (backends/api/playlists.Resolver) ------


class FakeResolver:
    """``entry(item, side)``: what the catalogue answers for a filed item."""

    def __init__(self, entries):
        self._entries = entries

    def entry(self, item, side):
        return self._entries.get((item.get("Id"), side))


SONG_LINE = "musicdb://songs/10.flac"


def _audio_resolver():
    return FakeResolver(
        {("a1", "Audio"): playlists.Entry(SONG_LINE, "Track", "A", 1, 60)}
    )


def _video_resolver():
    return FakeResolver({("m1", "Video"): playlists.Entry(PLUGIN_FILE, "Aliens")})


def test_failed_playlist_page_keeps_its_file_and_does_not_stop_others(tmp_path):
    class Api(FakeApi):
        def playlist_items(self, playlist_id, start_index=0, limit=100):
            if playlist_id == "bad":
                return {}
            return super().playlist_items(playlist_id, start_index, limit)

    root = tmp_path / "Kofin"
    root.mkdir()
    (root / "Old.m3u8").write_text("#EXTM3U\n", encoding="utf-8")
    state = FakeState()
    state.add_playlist_state("bad", "Audio", "Old.m3u8", "old")
    api = Api(
        playlist_list=[
            _audio_playlist("Old", "new", playlist_id="bad"),
            _audio_playlist("Gym", "new", playlist_id="good"),
        ],
        items_by_id={"good": [{"Id": "a1", "Type": "Audio"}]},
    )
    playlists.reconcile(
        api,
        state,
        {"Audio"},
        music_root=str(root),
        resolver=_audio_resolver(),
    )
    assert (root / "Old.m3u8").is_file()
    assert state.get_playlist_state("bad") is not None
    assert SONG_LINE in (root / "Gym.m3u8").read_text(encoding="utf-8")


def test_a_playlist_the_filesystem_refuses_stops_no_other(tmp_path):
    """A file that cannot be written is that playlist's alone: the others
    are written, the prune runs, and the refused one keeps its file and its
    state for the next pass."""
    root = tmp_path / "Kofin"
    root.mkdir()
    (root / "Stuck.m3u8").write_text("#EXTM3U\nold\n", encoding="utf-8")
    # The write goes through Stuck.m3u8.tmp, which a directory holds.
    (root / "Stuck.m3u8.tmp").mkdir()
    (root / "Gone.m3u8").write_text("#EXTM3U\n", encoding="utf-8")
    state = FakeState()
    state.add_playlist_state("stuck", "Audio", "Stuck.m3u8", "old")
    state.add_playlist_state("gone", "Audio", "Gone.m3u8", "old")
    api = FakeApi(
        playlist_list=[
            _audio_playlist("Stuck", "new", playlist_id="stuck"),
            _audio_playlist("Gym", "new", playlist_id="gym"),
        ],
        items_by_id={
            "stuck": [{"Id": "a1", "Type": "Audio"}],
            "gym": [{"Id": "a1", "Type": "Audio"}],
        },
    )
    playlists.reconcile(
        api, state, {"Audio"}, music_root=str(root), resolver=_audio_resolver()
    )
    assert SONG_LINE in (root / "Gym.m3u8").read_text(encoding="utf-8")
    assert (root / "Stuck.m3u8").read_text(encoding="utf-8") == "#EXTM3U\nold\n"
    assert state.get_playlist_state("stuck") == ("Audio", "Stuck.m3u8", "old")
    assert not (root / "Gone.m3u8").exists()
    assert state.get_playlist_state("gone") is None


def test_a_long_title_is_cut_to_a_name_the_filesystem_takes(tmp_path):
    """A file name has 255 bytes: a longer title is cut where a character
    ends, with room for the "(2)" of a second playlist of that title."""
    title = "Ω" * 200
    api = FakeApi(
        playlist_list=[
            _audio_playlist(title, "one", playlist_id="pl1"),
            _audio_playlist(title, "one", playlist_id="pl2"),
        ],
        items_by_id={
            "pl1": [{"Id": "a1", "Type": "Audio"}],
            "pl2": [{"Id": "a1", "Type": "Audio"}],
        },
    )
    state = FakeState()
    playlists.reconcile(
        api, state, {"Audio"}, music_root=str(tmp_path), resolver=_audio_resolver()
    )
    stem = "Ω" * (playlists.MAX_STEM_BYTES // 2)
    assert len((stem + " (9999).m3u8.tmp").encode("utf-8")) <= 255
    assert state.get_playlist_state("pl1")[1] == stem + ".m3u8"
    assert state.get_playlist_state("pl2")[1] == stem + " (2).m3u8"
    assert sorted(p.name for p in tmp_path.glob("*.m3u8")) == [
        stem + " (2).m3u8",
        stem + ".m3u8",
    ]

    # Changed and listed the other way round, each keeps its cut name.
    api._playlists = [
        _audio_playlist(title, "two", playlist_id="pl2"),
        _audio_playlist(title, "two", playlist_id="pl1"),
    ]
    playlists.reconcile(
        api, state, {"Audio"}, music_root=str(tmp_path), resolver=_audio_resolver()
    )
    assert state.get_playlist_state("pl1")[1] == stem + ".m3u8"
    assert state.get_playlist_state("pl2")[1] == stem + " (2).m3u8"


@pytest.mark.parametrize(
    "title, stored",
    [
        ("a" * 246, "a" * 246 + ".m3u8"),
        ("a" * 242, "a" * 242 + " (2).m3u8"),
    ],
    ids=["title", "numbered"],
)
def test_a_stored_name_past_the_cut_is_kept_while_the_title_matches(
    tmp_path, title, stored
):
    """The cut leaves room for a "(n)": a longer stem the filesystem took is
    the title's as much as the cut one, and a rewrite keeps its file."""
    (tmp_path / stored).write_text("#EXTM3U\n", encoding="utf-8")
    state = FakeState()
    state.add_playlist_state(
        "pl1", "Audio", stored, playlists.reference_checksum("old")
    )
    api = FakeApi(items_by_id={"pl1": [{"Id": "a1", "Type": "Audio"}]})

    playlists.apply_one(
        api,
        state,
        _audio_playlist(title, "new"),
        {"Audio"},
        music_root=str(tmp_path),
        resolver=_audio_resolver(),
    )

    assert state.get_playlist_state("pl1")[1] == stored
    assert [path.name for path in tmp_path.glob("*.m3u8")] == [stored]
    assert SONG_LINE in (tmp_path / stored).read_text(encoding="utf-8")


def test_a_title_the_filesystem_encoding_cannot_carry_folds_to_ascii(monkeypatch):
    """Kodi's Python can run with an ASCII filesystem encoding, where a
    name with an accent cannot be opened at all; anything it can carry is
    kept as it is."""
    assert playlists.safe_filename("Café Classics") == "Café Classics"
    monkeypatch.setattr(sys, "getfilesystemencoding", lambda: "ascii")
    assert playlists.safe_filename("Café Classics") == "Cafe Classics"
    assert playlists.safe_filename("日本 Mix") == "Mix"
    assert playlists.safe_filename("日本") == "playlist"
    assert playlists.safe_filename("Road Trip") == "Road Trip"


@pytest.mark.parametrize(
    "title, stem",
    [
        ("映画／アクション", "_"),
        ("Best／Hits", "Best_Hits"),
        ("‥／‥／‥／outside", ".._.._.._outside"),
        ("A：B", "A_B"),
    ],
)
def test_a_title_folded_to_ascii_holds_no_unsafe_character(monkeypatch, title, stem):
    """The fold makes them out of compatibility punctuation: a fullwidth
    solidus is a separator, a two-dot leader is "..", a fullwidth colon a
    character Windows refuses."""
    monkeypatch.setattr(sys, "getfilesystemencoding", lambda: "ascii")
    assert playlists.safe_filename(title) == stem


def test_a_name_that_leaves_the_folder_is_never_written(tmp_path, monkeypatch):
    root = tmp_path / "music" / "Kofin"
    root.mkdir(parents=True)
    monkeypatch.setattr(playlists, "safe_filename", lambda name: name)

    with pytest.raises(ValueError):
        playlists.write_playlist_file(str(root), "../outside", [], set())
    assert not (tmp_path / "music" / "outside.m3u8").exists()


def test_apply_one_keeps_the_filename_when_membership_changes(tmp_path):
    """A membership rewrite must overwrite Name.m3u8, not mint Name (2).m3u8,
    and a plugin row's line is the file name alone (video_playlist_line)."""
    api = FakeApi(items_by_id={"pl1": [{"Id": "m1", "Type": "Movie"}]})
    state = FakeState()
    playlist = {"Id": "pl1", "Name": "UHD", "MediaType": "Video", "Etag": "one"}
    root = str(tmp_path)
    resolver = _video_resolver()
    playlists.apply_one(
        api,
        state,
        playlist,
        {"Video"},
        video_root=root,
        resolver=resolver,
    )
    assert os.path.isfile(os.path.join(root, "UHD.m3u8"))
    assert not os.path.isfile(os.path.join(root, "UHD (2).m3u8"))
    text = open(os.path.join(root, "UHD.m3u8"), encoding="utf-8").read()
    assert PLUGIN_FILE in text
    assert PLUGIN_DIR + PLUGIN_FILE not in text

    playlist["Etag"] = "two"
    api._items["pl1"] = [{"Id": "m1", "Type": "Movie"}, {"Id": "m1", "Type": "Movie"}]
    playlists.apply_one(
        api,
        state,
        playlist,
        {"Video"},
        video_root=root,
        resolver=resolver,
    )
    assert os.path.isfile(os.path.join(root, "UHD.m3u8"))
    assert not os.path.isfile(os.path.join(root, "UHD (2).m3u8"))
    assert state.get_playlist_state("pl1")[1] == "UHD.m3u8"


def test_apply_one_rewrites_a_state_with_no_filename(tmp_path):
    """A stored state whose filename is empty is no copy to keep, whatever
    its checksum says: the file is written, as reconcile has always done."""
    api = FakeApi(items_by_id={"pl1": [{"Id": "m1", "Type": "Movie"}]})
    state = FakeState()
    state.add_playlist_state("pl1", "Video", "", playlists.reference_checksum("one"))
    playlist = {"Id": "pl1", "Name": "UHD", "MediaType": "Video", "Etag": "one"}
    root = str(tmp_path)

    assert playlists.apply_one(
        api, state, playlist, {"Video"}, video_root=root, resolver=_video_resolver()
    )
    assert os.path.isfile(os.path.join(root, "UHD.m3u8"))
    assert state.get_playlist_state("pl1")[1] == "UHD.m3u8"


def test_apply_one_does_not_steal_another_playlist_filename(tmp_path):
    other = tmp_path / "UHD.m3u8"
    other.write_text("#EXTM3U\n", encoding="utf-8")
    api = FakeApi(items_by_id={"pl2": [{"Id": "m1", "Type": "Movie"}]})
    state = FakeState()
    playlist = {"Id": "pl2", "Name": "UHD", "MediaType": "Video", "Etag": "one"}
    playlists.apply_one(
        api,
        state,
        playlist,
        {"Video"},
        video_root=str(tmp_path),
        resolver=_video_resolver(),
    )
    assert os.path.isfile(str(other))
    assert os.path.isfile(str(tmp_path / "UHD (2).m3u8"))
    assert state.get_playlist_state("pl2")[1] == "UHD (2).m3u8"


def test_apply_one_keeps_a_music_filename_when_membership_changes(tmp_path):
    """Same rule as the video rewrite: a track added must not mint Gym (2).m3u8."""
    api = FakeApi(items_by_id={"pl1": [{"Id": "a1", "Type": "Audio"}]})
    state = FakeState()
    playlist = _audio_playlist("Gym", "one")
    root = str(tmp_path)
    resolver = _audio_resolver()
    playlists.apply_one(
        api,
        state,
        playlist,
        {"Audio"},
        music_root=root,
        resolver=resolver,
    )
    assert os.path.isfile(os.path.join(root, "Gym.m3u8"))

    playlist["Etag"] = "two"
    api._items["pl1"] = [{"Id": "a1", "Type": "Audio"}, {"Id": "a1", "Type": "Audio"}]
    playlists.apply_one(
        api,
        state,
        playlist,
        {"Audio"},
        music_root=root,
        resolver=resolver,
    )
    assert os.path.isfile(os.path.join(root, "Gym.m3u8"))
    assert not os.path.isfile(os.path.join(root, "Gym (2).m3u8"))
    assert state.get_playlist_state("pl1")[1] == "Gym.m3u8"


def test_apply_one_keeps_a_disambiguated_music_filename(tmp_path):
    """``Gym (2).m3u8`` stays put when the base name is free.

    Recomputing the stem would rename it to ``Gym.m3u8`` and, on the next
    event, bounce it back if ``Gym.m3u8`` reappears.
    """
    api = FakeApi(items_by_id={"pl2": [{"Id": "a1", "Type": "Audio"}]})
    state = FakeState()
    state.add_playlist_state(
        "pl2", "Audio", "Gym (2).m3u8", playlists.reference_checksum("old")
    )
    (tmp_path / "Gym (2).m3u8").write_text("#EXTM3U\n", encoding="utf-8")
    playlist = _audio_playlist("Gym", "new", playlist_id="pl2")
    playlists.apply_one(
        api,
        state,
        playlist,
        {"Audio"},
        music_root=str(tmp_path),
        resolver=_audio_resolver(),
    )
    assert os.path.isfile(str(tmp_path / "Gym (2).m3u8"))
    assert not os.path.isfile(str(tmp_path / "Gym.m3u8"))
    assert state.get_playlist_state("pl2")[1] == "Gym (2).m3u8"


def test_reconcile_keeps_a_disambiguated_music_filename_on_update(tmp_path):
    """The changed playlist is listed first, so the base name is not reserved yet."""
    (tmp_path / "Gym.m3u8").write_text("#EXTM3U\nowned\n", encoding="utf-8")
    (tmp_path / "Gym (2).m3u8").write_text("#EXTM3U\n", encoding="utf-8")
    state = FakeState()
    state.add_playlist_state(
        "pl-base", "Audio", "Gym.m3u8", playlists.reference_checksum("same")
    )
    state.add_playlist_state(
        "pl-two", "Audio", "Gym (2).m3u8", playlists.reference_checksum("old")
    )
    api = FakeApi(
        playlist_list=[
            _audio_playlist("Gym", "new", playlist_id="pl-two"),
            _audio_playlist("Gym", "same", playlist_id="pl-base"),
        ],
        items_by_id={
            "pl-two": [{"Id": "a1", "Type": "Audio"}],
            "pl-base": [{"Id": "a1", "Type": "Audio"}],
        },
    )
    playlists.reconcile(
        api,
        state,
        {"Audio"},
        music_root=str(tmp_path),
        resolver=_audio_resolver(),
    )
    assert state.get_playlist_state("pl-two")[1] == "Gym (2).m3u8"
    assert state.get_playlist_state("pl-base")[1] == "Gym.m3u8"
    assert (tmp_path / "Gym.m3u8").read_text(encoding="utf-8") == "#EXTM3U\nowned\n"
    assert (tmp_path / "Gym (2).m3u8").is_file()
    rewritten = (tmp_path / "Gym (2).m3u8").read_text(encoding="utf-8")
    assert SONG_LINE in rewritten
    assert "owned" not in rewritten


def test_apply_one_renames_a_music_playlist_when_the_title_changes(tmp_path):
    api = FakeApi(items_by_id={"pl1": [{"Id": "a1", "Type": "Audio"}]})
    state = FakeState()
    playlist = _audio_playlist("Gym", "one")
    root = str(tmp_path)
    resolver = _audio_resolver()
    playlists.apply_one(
        api,
        state,
        playlist,
        {"Audio"},
        music_root=root,
        resolver=resolver,
    )
    playlist["Name"] = "Road Trip"
    playlist["Etag"] = "two"
    playlists.apply_one(
        api,
        state,
        playlist,
        {"Audio"},
        music_root=root,
        resolver=resolver,
    )
    assert not os.path.isfile(os.path.join(root, "Gym.m3u8"))
    assert os.path.isfile(os.path.join(root, "Road Trip.m3u8"))
    assert state.get_playlist_state("pl1")[1] == "Road Trip.m3u8"


def test_a_video_playlist_named_kofin_survives_the_smart_playlist_rewrite(
    tmp_path, monkeypatch
):
    """The video Kofin/ folder holds both the per-library smart playlists
    (.xsp) and the Jellyfin video playlists (.m3u8). The smart-playlist
    writer reconciles the folder by the ``kofin`` prefix, so a Jellyfin
    playlist whose title starts with "kofin" used to be pruned as a stale
    managed file and, its Etag unmoved, never written again. Only the
    materializer owns the .m3u8 files; this writer spares every one."""
    directory = tmp_path / "Kofin"
    directory.mkdir()
    monkeypatch.setattr(playlists, "managed_video_dir", lambda: str(directory))
    monkeypatch.setattr(playlists, "video_playlists_dir", lambda: str(tmp_path))
    (directory / "kofin night.m3u8").write_text("#EXTM3U\n", encoding="utf-8")
    (directory / "mine.xsp").write_text("<smartplaylist/>")
    stale = "kofinmovies" + "f" * 32 + ".xsp"
    (directory / stale).write_text("<smartplaylist/>")

    view = {
        "Id": "a" * 32,
        "Media": "movies",
        "Name": "Movies",
        "Path": "plugin://plugin.video.kofin/?mode=browse&node=lib",
    }
    playlists.write_video_playlists([(view, False)])

    names = {p.name for p in directory.iterdir()}
    assert "kofin night.m3u8" in names  # the Jellyfin playlist, spared
    assert ("kofinmovies" + "a" * 32 + ".xsp") in names  # the smart playlist written
    assert "mine.xsp" in names  # a hand-made file, spared
    assert stale not in names  # a stale managed smart playlist, pruned


def test_a_standing_playlist_whose_file_vanished_is_written_again(tmp_path):
    """The server's Etag does not move when the file is lost, so a standing
    playlist whose .m3u8 was removed from the folder would never return. The
    skip now also requires the file on disk, so a vanished one self-heals."""
    api = FakeApi(
        playlist_list=[
            {"Id": "pl1", "Name": "kofin night", "MediaType": "Video", "Etag": "one"}
        ],
        items_by_id={"pl1": [{"Id": "m1", "Type": "Movie"}]},
    )
    resolver = _video_resolver()
    root = tmp_path / "video"
    root.mkdir()
    state = FakeState()

    playlists.reconcile(api, state, {"Video"}, video_root=str(root), resolver=resolver)
    written = state.get_playlist_state("pl1")[1]
    assert (root / written).is_file()

    # Removed by something else; the Etag still stands.
    (root / written).unlink()
    assert playlists.apply_one(
        api,
        state,
        api.playlists()[0],
        {"Video"},
        video_root=str(root),
        resolver=resolver,
    )
    assert (root / written).is_file()

    # A full reconcile heals it too.
    (root / written).unlink()
    playlists.reconcile(api, state, {"Video"}, video_root=str(root), resolver=resolver)
    assert (root / written).is_file()


@pytest.mark.parametrize(
    "answer, pruned",
    [
        (HttpError(404, "GET /Items/pl1 -> 404"), True),
        (_audio_playlist("Gym", "one"), False),
        (HttpError(500, "GET /Items/pl1 -> 500"), False),
        (OSError("unreachable"), False),
    ],
    ids=["gone", "answers", "server-error", "unreachable"],
)
def test_a_playlist_the_listing_leaves_out_goes_on_the_servers_word_alone(
    tmp_path, answer, pruned
):
    """A listing proves nothing by what it leaves out: an empty one and an
    empty account look the same from here. The playlist is asked for by id,
    and only a 404 (deleted, or no longer the user's to see) takes its file
    and its state; the listing is otherwise trusted, an empty one included."""
    root = str(tmp_path / "Kofin")
    state = FakeState()
    stocked = FakeApi(
        playlist_list=[_audio_playlist("Gym", "one")],
        items_by_id={"pl1": [{"Id": "a1", "Type": "Audio", "Name": "T"}]},
    )
    playlists.reconcile(
        stocked, state, {"Audio"}, music_root=root, resolver=_audio_resolver()
    )
    directory = playlists.managed_dir(root)
    assert os.path.isfile(os.path.join(directory, "Gym.m3u8"))

    api = FakeApi(playlist_list=[], answers={"pl1": answer})
    stats = playlists.reconcile(
        api, state, {"Audio"}, music_root=root, resolver=_audio_resolver()
    )
    assert api.asked == ["pl1"]
    assert stats["pruned"] == int(pruned)
    assert os.path.isfile(os.path.join(directory, "Gym.m3u8")) is not pruned
    assert (state.get_playlist_state("pl1") is None) is pruned


def test_a_playlist_whose_etag_holds_is_not_read_again(tmp_path):
    """The Etag moves with every save of a playlist, so a copy written at
    the Etag the listing carries is current: neither a pass nor a single
    playlist reads its items again, and a playlist of a side this Kodi does
    not sync is never read at all."""
    root = str(tmp_path / "Kofin")
    state = FakeState()
    api = FakeApi(
        playlist_list=[
            _audio_playlist("Gym", "one"),
            {"Id": "pv", "Name": "Films", "MediaType": "Video", "Etag": "v"},
        ],
        items_by_id={
            "pl1": [{"Id": "a1", "Type": "Audio"}],
            "pv": [{"Id": "m1", "Type": "Movie"}],
        },
    )
    playlists.reconcile(
        api, state, {"Audio"}, music_root=root, resolver=_audio_resolver()
    )
    assert [request[0] for request in api.item_requests] == ["pl1"]

    api.item_requests.clear()
    stats = playlists.reconcile(
        api, state, {"Audio"}, music_root=root, resolver=_audio_resolver()
    )
    assert api.item_requests == []
    assert (stats["playlists"], stats["written"], stats["pruned"]) == (1, 0, 0)
    assert not playlists.apply_one(
        api,
        state,
        _audio_playlist("Gym", "one"),
        {"Audio"},
        music_root=root,
        resolver=_audio_resolver(),
    )
    assert api.item_requests == []

    # A save moves the Etag, and the playlist is read again.
    api._playlists[0] = _audio_playlist("Gym", "two")
    api._items["pl1"].append({"Id": "a1", "Type": "Audio"})
    stats = playlists.reconcile(
        api, state, {"Audio"}, music_root=root, resolver=_audio_resolver()
    )
    assert [request[0] for request in api.item_requests] == ["pl1"]
    assert stats["written"] == 1
    assert (tmp_path / "Kofin" / "Gym.m3u8").read_text(encoding="utf-8").count(
        SONG_LINE
    ) == 2


def test_a_new_playlist_never_writes_over_one_of_the_same_title(tmp_path):
    """The names that stand are taken before a playlist is named, and a
    rewrite keeps its stored name ahead of a new playlist, whatever order the
    server lists them in."""
    (tmp_path / "Gym.m3u8").write_text("#EXTM3U\nstanding\n", encoding="utf-8")
    (tmp_path / "Mix.m3u8").write_text("#EXTM3U\nmoved\n", encoding="utf-8")
    state = FakeState()
    state.add_playlist_state(
        "standing", "Audio", "Gym.m3u8", playlists.reference_checksum("same")
    )
    state.add_playlist_state(
        "moved", "Audio", "Mix.m3u8", playlists.reference_checksum("old")
    )
    songs = [{"Id": "a1", "Type": "Audio"}]
    api = FakeApi(
        playlist_list=[
            _audio_playlist("Gym", "new", playlist_id="new-gym"),
            _audio_playlist("Mix", "new", playlist_id="new-mix"),
            _audio_playlist("Gym", "same", playlist_id="standing"),
            _audio_playlist("Mix", "new", playlist_id="moved"),
        ],
        items_by_id={key: songs for key in ("new-gym", "new-mix", "moved")},
    )
    playlists.reconcile(
        api, state, {"Audio"}, music_root=str(tmp_path), resolver=_audio_resolver()
    )
    assert state.get_playlist_state("standing")[1] == "Gym.m3u8"
    assert state.get_playlist_state("new-gym")[1] == "Gym (2).m3u8"
    assert state.get_playlist_state("moved")[1] == "Mix.m3u8"
    assert state.get_playlist_state("new-mix")[1] == "Mix (2).m3u8"
    assert (tmp_path / "Gym.m3u8").read_text(encoding="utf-8") == (
        "#EXTM3U\nstanding\n"
    )
    assert SONG_LINE in (tmp_path / "Mix.m3u8").read_text(encoding="utf-8")


def _song_line(song_id):
    return "musicdb://songs/%s.flac" % song_id


def _songs_resolver(*song_ids):
    return FakeResolver(
        {
            (song_id, "Audio"): playlists.Entry(_song_line(song_id), song_id)
            for song_id in song_ids
        }
    )


def _stored(root, state, playlist_id, filename, etag, song_id):
    """A playlist Kodi has: its file, of one song, and its state at ``etag``."""
    (root / filename).write_text(
        playlists.render_m3u8([playlists.Entry(_song_line(song_id), song_id)]),
        encoding="utf-8",
    )
    state.add_playlist_state(
        playlist_id, "Audio", filename, playlists.reference_checksum(etag)
    )


def _songs_in(path):
    return [
        line.rsplit("/", 1)[1].split(".")[0]
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.startswith("musicdb://")
    ]


def _m3u8_names(root):
    return sorted(path.name for path in root.glob("*.m3u8"))


@pytest.mark.parametrize("renamed_first", [True, False], ids=["renamed", "kept"])
def test_a_renamed_playlist_never_takes_the_name_a_rewrite_keeps(
    tmp_path, renamed_first
):
    """The names the rewrites keep are claimed before any playlist is named:
    a playlist renamed to the title of another that moved in the same pass
    takes "(2)", whichever the server lists first, and the other keeps its
    file."""
    state = FakeState()
    _stored(tmp_path, state, "renamed", "Old.m3u8", "r1", "r")
    _stored(tmp_path, state, "kept", "Mix.m3u8", "k1", "k")
    listing = [
        _audio_playlist("Mix", "r2", playlist_id="renamed"),
        _audio_playlist("Mix", "k2", playlist_id="kept"),
    ]
    api = FakeApi(
        playlist_list=listing if renamed_first else listing[::-1],
        items_by_id={
            "renamed": [{"Id": "r", "Type": "Audio"}],
            "kept": [{"Id": "k", "Type": "Audio"}],
        },
    )
    playlists.reconcile(
        api,
        state,
        {"Audio"},
        music_root=str(tmp_path),
        resolver=_songs_resolver("r", "k"),
    )
    assert state.get_playlist_state("kept")[1] == "Mix.m3u8"
    assert state.get_playlist_state("renamed")[1] == "Mix (2).m3u8"
    assert _songs_in(tmp_path / "Mix.m3u8") == ["k"]
    assert _songs_in(tmp_path / "Mix (2).m3u8") == ["r"]
    assert _m3u8_names(tmp_path) == ["Mix (2).m3u8", "Mix.m3u8"]


@pytest.mark.parametrize("title", ["Foo", "Baz"], ids=["swap", "chain"])
@pytest.mark.parametrize("a_first", [True, False], ids=["a-first", "b-first"])
def test_a_name_a_renamed_playlist_leaves_stays_with_the_one_that_takes_it(
    tmp_path, title, a_first
):
    """A renamed playlist's old file goes once every playlist of the pass is
    named, and only while no other playlist holds that name: A renamed to
    B's title, B renamed away from it (to A's title, or a third)."""
    state = FakeState()
    _stored(tmp_path, state, "A", "Foo.m3u8", "a1", "a")
    _stored(tmp_path, state, "B", "Bar.m3u8", "b1", "b")
    listing = [
        _audio_playlist("Bar", "a2", playlist_id="A"),
        _audio_playlist(title, "b2", playlist_id="B"),
    ]
    api = FakeApi(
        playlist_list=listing if a_first else listing[::-1],
        items_by_id={
            "A": [{"Id": "a", "Type": "Audio"}],
            "B": [{"Id": "b", "Type": "Audio"}],
        },
    )
    playlists.reconcile(
        api,
        state,
        {"Audio"},
        music_root=str(tmp_path),
        resolver=_songs_resolver("a", "b"),
    )
    assert state.get_playlist_state("A")[1] == "Bar.m3u8"
    assert state.get_playlist_state("B")[1] == title + ".m3u8"
    assert _songs_in(tmp_path / "Bar.m3u8") == ["a"]
    assert _songs_in(tmp_path / (title + ".m3u8")) == ["b"]
    assert _m3u8_names(tmp_path) == sorted(["Bar.m3u8", title + ".m3u8"])


@pytest.mark.parametrize("title", ["Mix", "Jam"], ids=["kept", "renamed"])
def test_a_playlist_whose_read_fails_keeps_its_file_and_its_name(tmp_path, title):
    """A playlist the server does not give the items of keeps its file, and
    its name stays taken, whether its title still matches the file or not:
    a new playlist of the file's title takes "(2)"."""

    class Api(FakeApi):
        def playlist_items(self, playlist_id, start_index=0, limit=100):
            if playlist_id == "failing":
                return {}
            return super().playlist_items(playlist_id, start_index, limit)

    state = FakeState()
    _stored(tmp_path, state, "failing", "Mix.m3u8", "f1", "f")
    api = Api(
        playlist_list=[
            _audio_playlist("Mix", "n1", playlist_id="new"),
            _audio_playlist(title, "f2", playlist_id="failing"),
        ],
        items_by_id={"new": [{"Id": "n", "Type": "Audio"}]},
    )
    playlists.reconcile(
        api,
        state,
        {"Audio"},
        music_root=str(tmp_path),
        resolver=_songs_resolver("f", "n"),
    )
    assert _songs_in(tmp_path / "Mix.m3u8") == ["f"]
    assert state.get_playlist_state("failing") == (
        "Audio",
        "Mix.m3u8",
        playlists.reference_checksum("f1"),
    )
    assert state.get_playlist_state("new")[1] == "Mix (2).m3u8"
    assert _songs_in(tmp_path / "Mix (2).m3u8") == ["n"]


def test_a_playlist_whose_read_fails_leaves_a_name_another_took_first(tmp_path):
    """A playlist renamed away from its file, whose read then fails, keeps
    no claim on a name another playlist of the pass has written: that one
    keeps it, and the failing one's state goes, to be written anew."""

    class Api(FakeApi):
        def playlist_items(self, playlist_id, start_index=0, limit=100):
            if playlist_id == "failing":
                return {}
            return super().playlist_items(playlist_id, start_index, limit)

    state = FakeState()
    _stored(tmp_path, state, "failing", "Mix.m3u8", "f1", "f")
    _stored(tmp_path, state, "renamed", "Old.m3u8", "r1", "r")
    api = Api(
        playlist_list=[
            _audio_playlist("Mix", "r2", playlist_id="renamed"),
            _audio_playlist("Jam", "f2", playlist_id="failing"),
        ],
        items_by_id={"renamed": [{"Id": "r", "Type": "Audio"}]},
    )
    playlists.reconcile(
        api,
        state,
        {"Audio"},
        music_root=str(tmp_path),
        resolver=_songs_resolver("f", "r"),
    )
    assert state.get_playlist_state("renamed")[1] == "Mix.m3u8"
    assert _songs_in(tmp_path / "Mix.m3u8") == ["r"]
    assert state.get_playlist_state("failing") is None
    assert _m3u8_names(tmp_path) == ["Mix.m3u8"]


def test_a_playlist_that_leaves_its_side_gives_its_name_to_a_new_one(tmp_path):
    """A playlist that is no longer one playlist of its side (mixed) gives
    its name up, and a new playlist of its title takes the name; the state
    whose file the new one now holds goes."""
    state = FakeState()
    _stored(tmp_path, state, "mixed", "Mix.m3u8", "m1", "m")
    api = FakeApi(
        playlist_list=[
            _audio_playlist("Mix", "n1", playlist_id="new"),
            _audio_playlist("Mix", "m2", playlist_id="mixed"),
        ],
        items_by_id={
            "mixed": [{"Id": "m", "Type": "Audio"}, {"Id": "v", "Type": "Movie"}],
            "new": [{"Id": "n", "Type": "Audio"}],
        },
    )
    playlists.reconcile(
        api,
        state,
        {"Audio"},
        music_root=str(tmp_path),
        resolver=_songs_resolver("m", "n"),
    )
    assert state.get_playlist_state("mixed") is None
    assert state.get_playlist_state("new")[1] == "Mix.m3u8"
    assert _songs_in(tmp_path / "Mix.m3u8") == ["n"]
    assert _m3u8_names(tmp_path) == ["Mix.m3u8"]


def test_a_left_out_playlist_whose_file_a_new_one_took_leaves_its_state(tmp_path):
    """A playlist the listing leaves out and a new one of its title in one
    pass: the new one takes the name, and the state of the one left out,
    whose file is the new one's now, goes without a request. Listed again
    after all, it is written as "(2)"."""
    state = FakeState()
    _stored(tmp_path, state, "old", "Mix.m3u8", "o1", "o")
    items = {
        "old": [{"Id": "o", "Type": "Audio"}],
        "new": [{"Id": "n", "Type": "Audio"}],
    }
    api = FakeApi(
        playlist_list=[_audio_playlist("Mix", "n1", playlist_id="new")],
        items_by_id=items,
    )
    resolver = _songs_resolver("o", "n")
    playlists.reconcile(
        api, state, {"Audio"}, music_root=str(tmp_path), resolver=resolver
    )
    assert api.asked == []
    assert state.get_playlist_state("old") is None
    assert state.get_playlist_state("new")[1] == "Mix.m3u8"
    assert _songs_in(tmp_path / "Mix.m3u8") == ["n"]

    api = FakeApi(
        playlist_list=[
            _audio_playlist("Mix", "n1", playlist_id="new"),
            _audio_playlist("Mix", "o1", playlist_id="old"),
        ],
        items_by_id=items,
    )
    playlists.reconcile(
        api, state, {"Audio"}, music_root=str(tmp_path), resolver=resolver
    )
    assert state.get_playlist_state("new")[1] == "Mix.m3u8"
    assert state.get_playlist_state("old")[1] == "Mix (2).m3u8"
    assert _songs_in(tmp_path / "Mix.m3u8") == ["n"]
    assert _songs_in(tmp_path / "Mix (2).m3u8") == ["o"]


def test_forget_takes_the_file_and_the_state_of_a_gone_playlist(tmp_path):
    (tmp_path / "Gym.m3u8").write_text("#EXTM3U\n", encoding="utf-8")
    (tmp_path / "Other.m3u8").write_text("#EXTM3U\n", encoding="utf-8")
    state = FakeState()
    state.add_playlist_state("pl1", "Audio", "Gym.m3u8", "sum")
    state.add_playlist_state("pl2", "Audio", "Other.m3u8", "sum")
    assert playlists.forget(state, "pl1", music_root=str(tmp_path))
    assert not (tmp_path / "Gym.m3u8").exists()
    assert state.get_playlist_state("pl1") is None
    assert (tmp_path / "Other.m3u8").exists()
    assert not playlists.forget(state, "pl1", music_root=str(tmp_path))


def test_a_server_playlist_on_the_reserved_name_moves_off_it_and_leaves_the_view(
    tmp_path,
):
    """A server playlist synced as "Downloaded music.m3u8" before the stem
    was reserved moves to "(2)" on its next pass, its Etag unchanged or not,
    and never takes the download list with it: the list writes the same file,
    so the old name goes only while it is still the playlist's own copy."""
    from kofin.sync import playlists as pl

    view = "#EXTM3U\ndownloaded\n"
    playlist = _audio_playlist("Downloaded music", "same")
    api = FakeApi(
        playlist_list=[playlist], items_by_id={"pl1": [{"Id": "a1", "Type": "Audio"}]}
    )
    resolver = _audio_resolver()
    moved = "Downloaded music (2).m3u8"
    for run in ("reconcile", "apply_one"):
        root = tmp_path / run
        root.mkdir()
        (root / pl.DOWNLOADED_MUSIC_M3U8).write_text(view, encoding="utf-8")
        state = FakeState()
        state.add_playlist_state(
            "pl1", "Audio", pl.DOWNLOADED_MUSIC_M3U8, pl.reference_checksum("same")
        )
        if run == "reconcile":
            pl.reconcile(api, state, {"Audio"}, str(root), resolver=resolver)
        else:
            pl.apply_one(
                api,
                state,
                playlist,
                {"Audio"},
                str(root),
                resolver=resolver,
            )
        assert state.get_playlist_state("pl1")[1] == moved
        assert SONG_LINE in (root / moved).read_text(encoding="utf-8")
        assert (root / pl.DOWNLOADED_MUSIC_M3U8).read_text(encoding="utf-8") == view
    # No list was ever written over it: the old name is the playlist's copy.
    for run in ("reconcile", "apply_one"):
        root = tmp_path / ("copy-" + run)
        root.mkdir()
        state = FakeState()
        state.add_playlist_state(
            "pl1", "Audio", pl.DOWNLOADED_MUSIC_M3U8, pl.reference_checksum("same")
        )
        pl.apply_one(
            api,
            state,
            playlist,
            {"Audio"},
            str(root),
            resolver=resolver,
        )
        (root / moved).rename(root / pl.DOWNLOADED_MUSIC_M3U8)
        state.add_playlist_state(
            "pl1", "Audio", pl.DOWNLOADED_MUSIC_M3U8, pl.reference_checksum("same")
        )
        if run == "reconcile":
            pl.reconcile(api, state, {"Audio"}, str(root), resolver=resolver)
        else:
            pl.apply_one(
                api,
                state,
                playlist,
                {"Audio"},
                str(root),
                resolver=resolver,
            )
        assert sorted(p.name for p in root.glob("*.m3u8")) == [moved]


def test_the_sweep_leaves_a_views_temporary_file_to_its_writer(tmp_path):
    """A pass removes what a write of its own left half done, but the
    download workers write the Downloaded-music view on threads of their
    own, and the view's temporary file may be open while a pass runs."""
    root = tmp_path / "Kofin"
    root.mkdir()
    view = root / (playlists.DOWNLOADED_MUSIC_M3U8 + ".tmp")
    view.write_text("#EXTM3U\n", encoding="utf-8")
    (root / "Gym.m3u8.tmp").write_text("#EXTM3U\n", encoding="utf-8")
    api = FakeApi(
        playlist_list=[_audio_playlist("Gym", "one")],
        items_by_id={"pl1": [{"Id": "a1", "Type": "Audio"}]},
    )
    playlists.reconcile(
        api, FakeState(), {"Audio"}, music_root=str(root), resolver=_audio_resolver()
    )
    assert view.is_file()
    assert not (root / "Gym.m3u8.tmp").exists()
    assert (root / "Gym.m3u8").is_file()
