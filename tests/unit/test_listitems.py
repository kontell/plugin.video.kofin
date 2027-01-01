import pytest

from kofin.core import urls
from kofin.plugin import listitems
from tests.unit.fakes import FakeAddon

SERVER = "http://s:8096"


@pytest.fixture(autouse=True)
def fake_addon(monkeypatch):
    FakeAddon.store = {}
    monkeypatch.setattr("xbmcaddon.Addon", FakeAddon)
    return FakeAddon


def test_path_for_playable_and_folder():
    assert (
        listitems.path_for({"Type": "Movie", "Id": "m1"})
        == "plugin://plugin.video.kofin/?mode=play&id=m1"
    )
    series_path = listitems.path_for({"Type": "Series", "Id": "s1"})
    assert "mode=browse" in series_path and "folder=s1" in series_path
    assert "type=series" in series_path


def test_is_folder():
    assert listitems.is_folder({"Type": "Series"}) is True
    assert listitems.is_folder({"Type": "Movie"}) is False
    assert listitems.is_folder({"Type": "Video", "IsFolder": True}) is False
    assert listitems.is_folder({"Type": "Unknown", "IsFolder": True}) is True


def test_resume_and_playcount():
    item = {
        "RunTimeTicks": 60 * 10_000_000,
        "UserData": {
            "PlaybackPositionTicks": 30 * 10_000_000,
            "PlayCount": 0,
            "Played": True,
        },
    }
    position, total = listitems.resume_of(item)
    assert (position, total) == (30.0, 60.0)
    assert listitems.playcount_of(item) == 1
    assert listitems.playcount_of({"UserData": {"PlayCount": 3, "Played": True}}) == 3
    assert listitems.playcount_of({}) == 0


def test_playcount_follows_played_not_the_count():
    """An item marked unwatched is unwatched, whatever its history.

    Jellyfin keeps PlayCount when Played goes false, so the count on its own
    says "has been watched before", not "is watched".
    """
    unmarked = {"UserData": {"PlayCount": 4, "Played": False}}
    assert listitems.playcount_of(unmarked) == 0
    # ...and one still in progress, which is the same shape plus a position.
    rewatching = {
        "UserData": {
            "PlayCount": 2,
            "Played": False,
            "PlaybackPositionTicks": 300 * 10_000_000,
        }
    }
    assert listitems.playcount_of(rewatching) == 0


def test_resume_of_carries_the_resume_offset(fake_addon):
    # The listing has to advertise the position playback will actually start
    # at, or Kodi's resume prompt names one time and lands on another.
    fake_addon.store["resumeJumpBack"] = "-10"
    item = {
        "RunTimeTicks": 600 * 10_000_000,
        "UserData": {"PlaybackPositionTicks": 300 * 10_000_000},
    }
    assert listitems.resume_of(item) == (290.0, 600.0)


def test_resume_of_with_a_precomputed_offset_never_reads_settings(monkeypatch):
    """Listings pass resume_offset once for the whole page: every read builds
    a fresh Addon (settings.get_addon)."""

    def forbidden() -> float:
        raise AssertionError("resume_offset must not be read when one is passed")

    monkeypatch.setattr(listitems.settings, "resume_offset", forbidden)
    item = {
        "RunTimeTicks": 600 * 10_000_000,
        "UserData": {"PlaybackPositionTicks": 300 * 10_000_000},
    }
    assert listitems.resume_of(item, offset=10.0) == (290.0, 600.0)


def test_build_threads_the_precomputed_offset_through(monkeypatch):
    """build(resume_offset=...) must reach resume_of without a settings read,
    or the hoist in browse._add_items silently stops paying."""

    def forbidden() -> float:
        raise AssertionError("build with resume_offset read the setting anyway")

    monkeypatch.setattr(listitems.settings, "resume_offset", forbidden)
    item = {
        "Id": "m1",
        "Type": "Movie",
        "Name": "M",
        "RunTimeTicks": 600 * 10_000_000,
        "UserData": {"PlaybackPositionTicks": 300 * 10_000_000},
    }
    listitems.build(item, "http://s:8096", resume_offset=0.0)


def test_art_primary_and_backdrop():
    art = listitems.art_for(
        {
            "Id": "m1",
            "ImageTags": {"Primary": "p1", "Logo": "l1"},
            "BackdropImageTags": ["b1"],
        },
        SERVER,
    )
    assert art["poster"] == "http://s:8096/Items/m1/Images/Primary?tag=p1"
    assert art["clearlogo"].endswith("Logo?tag=l1")
    assert art["fanart"] == "http://s:8096/Items/m1/Images/Backdrop/0?tag=b1"


def test_art_parent_fallbacks_for_episode():
    art = listitems.art_for(
        {
            "Id": "e1",
            "Type": "Episode",
            "ImageTags": {"Primary": "ep"},
            "SeriesId": "s1",
            "SeriesPrimaryImageTag": "sp",
            "ParentBackdropItemId": "s1",
            "ParentBackdropImageTags": ["sb"],
        },
        SERVER,
    )
    assert art["thumb"].endswith("e1/Images/Primary?tag=ep")
    assert art["poster"].endswith("s1/Images/Primary?tag=sp")
    assert art["tvshow.poster"].endswith("s1/Images/Primary?tag=sp")
    assert art["fanart"].endswith("s1/Images/Backdrop/0?tag=sb")


class RecordingTag:
    """Records resume point and media type; ignores every other setter."""

    def __init__(self):
        self.resume_calls = []
        self.media_type = None

    def setResumePoint(self, time, totaltime=0.0):
        self.resume_calls.append((time, totaltime))

    def setMediaType(self, media_type):
        self.media_type = media_type

    def __getattr__(self, name):
        return lambda *args, **kwargs: None


class RecordingListItem:
    def __init__(self, label="", offscreen=False):
        self.tag = RecordingTag()
        self.music_tag = RecordingTag()
        self.properties = {}

    def getVideoInfoTag(self):
        return self.tag

    def getMusicInfoTag(self):
        return self.music_tag

    def setProperty(self, key, value):
        self.properties[key] = value

    def __getattr__(self, name):
        return lambda *args, **kwargs: None


EPISODE = {
    "Type": "Episode",
    "Name": "An Episode",
    "RunTimeTicks": 600 * 10_000_000,
    "UserData": {"PlaybackPositionTicks": 300 * 10_000_000},
}

VIEW = {
    "Type": "CollectionFolder",
    "Name": "Movies",
    "Id": "v1",
    "CollectionType": "movies",
    "Overview": "All the movies",
    "ImageTags": {"Primary": "p1"},
}


@pytest.fixture
def recorded(monkeypatch):
    items = []

    def factory(label="", offscreen=False):
        item = RecordingListItem(label, offscreen)
        items.append(item)
        return item

    monkeypatch.setattr("xbmcgui.ListItem", factory)
    return items


PLAYER = "plugin://plugin.video.youtube/play/?video_id="


@pytest.mark.parametrize(
    "url, plays",
    [
        ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", PLAYER + "dQw4w9WgXcQ"),
        ("http://youtube.com/watch?v=dQw4w9WgXcQ&t=42s", PLAYER + "dQw4w9WgXcQ"),
        ("https://m.youtube.com/watch?app=m&v=dQw4w9WgXcQ", PLAYER + "dQw4w9WgXcQ"),
        (" https://youtu.be/dQw4-9W_XcQ?si=x ", PLAYER + "dQw4-9W_XcQ"),
        ("HTTPS://YOUTU.BE/dQw4w9WgXcQ", PLAYER + "dQw4w9WgXcQ"),
        ("https://WWW.YouTube.com/watch?v=dQw4w9WgXcQ", PLAYER + "dQw4w9WgXcQ"),
        ("https://www.youtube.com/shorts/dQw4w9WgXcQ", PLAYER + "dQw4w9WgXcQ"),
        ("https://www.youtube-nocookie.com/embed/dQw4w9WgXcQ", PLAYER + "dQw4w9WgXcQ"),
        (
            "https://cdn.example.com/a/Trailer.MP4?k=1",
            "https://cdn.example.com/a/Trailer.MP4?k=1",
        ),
        # A button for any of these could only fail.
        ("https://www.youtube.com/watch?v=", ""),
        ("https://www.youtube.com/watch?v=dQw4w9WgXcQtoolong", ""),
        ("https://www.youtube.com/user/studio", ""),
        ("https://notyoutube.com/watch?v=dQw4w9WgXcQ", ""),
        ("https://vimeo.com/123456", ""),
        ("plugin://plugin.video.kofin/?mode=delete&id=1", ""),
        ("smb://nas/trailer.mp4", ""),
        ("http:///trailer.mp4", ""),
        ("https://[broken", ""),
        ("", ""),
        (None, ""),
    ],
)
def test_a_trailer_is_an_address_kodi_can_play_or_none(url, plays):
    assert listitems.trailer_url({"RemoteTrailers": [{"Url": url}]}) == plays


def test_the_first_trailer_that_plays_is_the_one():
    item = {
        "RemoteTrailers": [
            {"Url": "https://www.youtube.com/watch?v="},
            {"Url": "http:///trailer.mp4"},
            None,
            {"Url": "https://youtu.be/dQw4w9WgXcQ"},
            {"Url": "https://youtu.be/aaaaaaaaaaa"},
        ]
    }
    assert listitems.trailer_url(item) == PLAYER + "dQw4w9WgXcQ"
    assert listitems.trailer_url({"RemoteTrailers": None}) == ""
    assert listitems.trailer_url({}) == ""


@pytest.mark.parametrize("kind", ["Movie", "Series"])
def test_a_listing_row_carries_its_trailer(monkeypatch, kind):
    from unittest.mock import Mock

    tag = Mock()
    monkeypatch.setattr("xbmcgui.ListItem.getVideoInfoTag", lambda self: tag)
    item = {"Id": "a", "Type": kind, "Name": "A"}
    listitems.build(item, SERVER)
    tag.setTrailer.assert_not_called()
    item["RemoteTrailers"] = [{"Url": "https://youtu.be/dQw4w9WgXcQ"}]
    listitems.build(item, SERVER)
    tag.setTrailer.assert_called_once_with(PLAYER + "dQw4w9WgXcQ")


def test_build_stamps_the_items_own_resume_point_by_default(recorded):
    listitems.build(EPISODE, SERVER)
    assert recorded[-1].tag.resume_calls == [(300.0, 600.0)]


def test_build_resume_override_states_the_start_position(recorded):
    listitems.build(EPISODE, SERVER, resume_seconds=120.0)
    assert recorded[-1].tag.resume_calls == [(120.0, 600.0)]


def test_build_with_a_zero_override_stamps_nothing(recorded):
    # A stamped resume point cannot be cleared afterwards and Kodi resumes on
    # its presence, so "start at 0" has to mean the setter is never called.
    listitems.build(EPISODE, SERVER, resume_seconds=0.0)
    assert recorded[-1].tag.resume_calls == []


def test_build_stamps_a_zero_point_on_a_listing_row_with_a_runtime(recorded):
    """A zero point *with a total* reads to Kodi as set-and-nothing-to-resume:
    not resumable, and -- the point of stamping it -- no fallback to the
    bookmark Kodi saved for this plugin path the last time the item was
    stopped (VideoUtils.cpp GetNonFolderItemResumeInformation)."""
    fresh = dict(EPISODE, UserData={})
    listitems.build(fresh, SERVER)
    assert recorded[-1].tag.resume_calls == [(0.0, 600.0)]


def test_build_stamps_nothing_without_a_runtime(recorded):
    """No total means no point to stamp: Kodi reads "set" off the total."""
    listitems.build({"Type": "Episode", "Name": "No runtime", "UserData": {}}, SERVER)
    assert recorded[-1].tag.resume_calls == []


def test_cast_carries_the_persons_portrait(recorded, monkeypatch):
    """A URL, fetched by Kodi only when the info dialog draws the cast; people
    without a portrait get none rather than a path to nowhere, and crew keep
    out of the cast list."""
    actors = []
    monkeypatch.setattr(
        listitems.xbmc,
        "Actor",
        lambda name, role, order, thumbnail: actors.append(
            (name, role, order, thumbnail)
        ),
    )
    item = {
        "Type": "Movie",
        "Name": "...And Justice for All",
        "People": [
            {
                "Name": "Al Pacino",
                "Role": "Arthur Kirkland",
                "Type": "Actor",
                "Id": "p1",
                "PrimaryImageTag": "t1",
            },
            {"Name": "No Portrait", "Role": "Judge", "Type": "Actor", "Id": "p2"},
            {"Name": "Norman Jewison", "Type": "Director", "Id": "p3"},
        ],
    }
    listitems.build(item, SERVER)
    assert actors == [
        (
            "Al Pacino",
            "Arthur Kirkland",
            0,
            SERVER + "/Items/p1/Images/Primary?tag=t1" + listitems.person_query(),
        ),
        ("No Portrait", "Judge", 1, ""),
    ]


def test_build_does_not_stamp_mediatype_on_library_views(recorded):
    """CollectionFolder/UserView are containers, not video media rows."""
    listitems.build(VIEW, SERVER)
    assert recorded[-1].tag.media_type is None


def test_build_stamps_mediatype_on_episodes(recorded):
    listitems.build(EPISODE, SERVER)
    assert recorded[-1].tag.media_type == "episode"


def test_an_audiobook_is_a_playable_audio_row(recorded):
    """Jellyfin's AudioBook is an Audio item: the play route, a music tag,
    and IsPlayable for Kodi to resolve it."""
    book = {"Type": "AudioBook", "Id": "b1", "Name": "Chapter One"}
    assert listitems.path_for(book) == listitems.play_path("b1")
    assert listitems.is_folder(book) is False

    listitems.build(book, SERVER)

    assert recorded[-1].properties.get("IsPlayable") == "true"
    assert recorded[-1].music_tag.media_type == "song"
    assert recorded[-1].tag.media_type is None


def test_a_rows_item_is_read_back_out_of_its_url():
    """Kodi names the row by this URL when it announces a change of it, and
    a library row's, a play with more to it and another add-on's are none."""
    movie = {"Type": "Movie", "Id": "m1", "Name": "Heat"}
    assert urls.row_item_id(listitems.path_for(movie)) == "m1"
    for other in (
        "",
        urls.play_path(""),
        urls.play_path("m1") + "&transcode=1&bitrate=3",
        urls.plugin_url({"mode": "browse", "folder": "m1", "type": "movie"}),
        urls.BASE_URL + "native/key/lib/movies/m1/?mode=play&id=m1",
        "plugin://plugin.video.other/?mode=play&id=m1",
    ):
        assert urls.row_item_id(other) == "", other


@pytest.mark.parametrize("item_type", ["Book", "Person", "Unknown"])
def test_a_row_kodi_cannot_play_is_not_marked_playable(recorded, item_type):
    """IsPlayable makes Kodi resolve the row's URL, and a browse URL answers
    that with a listing: only the rows the play route answers carry it."""
    item = {"Type": item_type, "Id": "x1", "Name": "Not media"}
    assert "mode=play" not in listitems.path_for(item)

    listitems.build(item, SERVER)

    assert "IsPlayable" not in recorded[-1].properties


@pytest.mark.parametrize(
    "item_type", ["Playlist", "Folder", "Person", "Book", "TvChannel"]
)
def test_a_type_kodi_has_no_media_type_for_takes_none(recorded, item_type):
    """addon.xml offers "Play with transcoding" on a kofin row whose DBTYPE is
    video, so a playlist, a folder or a person must not carry it."""
    listitems.build({"Type": item_type, "Id": "x1", "Name": "Row"}, SERVER)
    assert recorded[-1].tag.media_type is None


@pytest.mark.parametrize("item_type", ["Video", "Trailer", "Recording"])
def test_the_video_kinds_without_a_library_type_take_video(recorded, item_type):
    listitems.build({"Type": item_type, "Id": "x1", "Name": "Row"}, SERVER)
    assert recorded[-1].tag.media_type == "video"


def test_every_playable_kind_is_marked_playable(recorded):
    for item_type in sorted(listitems.PLAYABLE_TYPES):
        listitems.build({"Type": item_type, "Id": "x1", "Name": "Media"}, SERVER)
        assert recorded[-1].properties.get("IsPlayable") == "true", item_type


@pytest.mark.parametrize(
    "stream, expected",
    [
        # The DOVI* variants all carry DvProfile, which is why the profile and
        # not the range type is what decides Dolby Vision.
        ({"VideoRangeType": "DOVIWithHDR10", "DvProfile": 8}, "dolbyvision"),
        ({"VideoRangeType": "DOVIWithHDR10Plus", "DvProfile": 10}, "dolbyvision"),
        ({"VideoRangeType": "DOVIInvalid", "DvProfile": 5}, "dolbyvision"),
        ({"VideoRangeType": "DOVI", "DvProfile": 5}, "dolbyvision"),
        ({"VideoRangeType": "HDR10"}, "hdr10"),
        ({"VideoRangeType": "HDR10Plus"}, "hdr10"),
        ({"VideoRangeType": "HLG"}, "hlg"),
        ({"VideoRangeType": "DOVIWithHLG"}, "hlg"),  # no profile: HLG is left
        ({"VideoRangeType": "SDR"}, ""),
        ({}, ""),
    ],
)
def test_hdr_type_mapping(stream, expected):
    assert listitems.hdr_type(stream) == expected


def test_build_passes_hdr_type_to_the_video_stream(recorded, monkeypatch):
    """Kodistubs' VideoStreamDetail stores nothing and its getters return
    constants, so the call is what there is to assert on."""
    calls = []
    monkeypatch.setattr(
        listitems.xbmc,
        "VideoStreamDetail",
        lambda **kwargs: calls.append(kwargs),
    )
    item = dict(
        EPISODE,
        MediaStreams=[
            {
                "Type": "Video",
                "Width": 3840,
                "Height": 2160,
                "Codec": "hevc",
                "VideoRangeType": "DOVIWithHDR10",
                "DvProfile": 8,
            }
        ],
    )
    listitems.build(item, SERVER)
    assert calls == [
        {
            "width": 3840,
            "height": 2160,
            "codec": "hevc",
            "duration": 600,
            "hdrtype": "dolbyvision",
        }
    ]


def test_art_query_is_memoised_for_a_moment(monkeypatch):
    """Each settings read builds a fresh Addon, so the query is read once per
    two seconds, not twice per item."""
    from kofin.plugin import listitems

    reads = []

    def get_int(key):
        reads.append(key)
        return 1080

    monkeypatch.setattr(listitems.settings, "get_int", get_int)
    monkeypatch.setattr(listitems.settings, "get_bool", lambda key: True)
    listitems.forget_art_query()
    first = listitems.art_query()
    for _ in range(50):
        assert listitems.art_query() == first
    assert first == "&MaxHeight=1080&Quality=90"
    assert reads == ["maxArtResolution"]
    listitems.forget_art_query()
    monkeypatch.setattr(listitems.settings, "get_int", lambda key: 0)
    assert listitems.art_query() == ""
    listitems.forget_art_query()


def test_automatic_caps_each_image_at_the_height_kodi_caches_it(monkeypatch):
    """Kodi caches a 16:9 image at 1080 and any other at 720: a backdrop, a
    landscape thumb and an episode's own still are wide; a poster, a logo and
    the show's poster on an episode are not."""
    from kofin.plugin import listitems

    monkeypatch.setattr(listitems.settings, "get_int", lambda key: -1)
    monkeypatch.setattr(listitems.settings, "get_bool", lambda key: True)
    listitems.forget_art_query()
    tall, wide = "&MaxHeight=720&Quality=90", "&MaxHeight=1080&Quality=90"
    episode = {
        "Id": "e1",
        "Type": "Episode",
        "ImageTags": {"Primary": "p", "Thumb": "t", "Logo": "l"},
        "BackdropImageTags": ["b"],
        "SeriesId": "s1",
        "SeriesPrimaryImageTag": "sp",
    }
    movie = {"Id": "m1", "Type": "Movie", "ImageTags": {"Primary": "p"}}

    art = listitems.art_for(episode, SERVER)
    poster = listitems.art_for(movie, SERVER)["poster"]

    assert art["thumb"].endswith("/Items/e1/Images/Primary?tag=p" + wide)
    assert art["landscape"].endswith("?tag=t" + wide)
    assert art["fanart"].endswith("/Backdrop/0?tag=b" + wide)
    assert art["clearlogo"].endswith("?tag=l" + tall)
    assert art["poster"].endswith("/Items/s1/Images/Primary?tag=sp" + tall)
    assert poster.endswith("/Items/m1/Images/Primary?tag=p" + tall)
    assert listitems.art_inputs() == [tall, wide]
    assert listitems.person_query() == "&MaxHeight=400&MaxWidth=400&Quality=90"
    listitems.forget_art_query()


def test_a_fixed_cap_is_one_query_for_every_image(monkeypatch):
    from kofin.plugin import listitems

    for cap, query in ((480, "&MaxHeight=480"), (0, "")):
        monkeypatch.setattr(listitems.settings, "get_int", lambda key, cap=cap: cap)
        monkeypatch.setattr(listitems.settings, "get_bool", lambda key: False)
        listitems.forget_art_query()
        assert listitems.art_query() == listitems.art_query(wide=True) == query
        assert listitems.art_inputs() == query
    listitems.forget_art_query()


def test_a_persons_portrait_is_capped_at_400_whatever_the_artwork_cap(monkeypatch):
    """The video scanner caches a row's actor thumbs at import, and a
    portrait is a thumb beside a name, so the artwork cap alone is too high
    for it."""
    person = {"Id": "p1", "PrimaryImageTag": "t1"}
    cases = (
        (1080, True, "&MaxHeight=400&MaxWidth=400&Quality=90"),
        (720, False, "&MaxHeight=400&MaxWidth=400"),
        # A viewer's cap below 400 is the cap.
        (240, True, "&MaxHeight=240&MaxWidth=240&Quality=90"),
        # No artwork cap at all is not no cap for a portrait.
        (0, True, "&MaxHeight=400&MaxWidth=400&Quality=90"),
    )
    for cap, compress, query in cases:
        monkeypatch.setattr(listitems.settings, "get_int", lambda key, cap=cap: cap)
        monkeypatch.setattr(
            listitems.settings, "get_bool", lambda key, compress=compress: compress
        )
        listitems.forget_art_query()
        assert (
            listitems.person_thumb("http://s", person)
            == "http://s/Items/p1/Images/Primary?tag=t1" + query
        )
    # The posters keep the cap the viewer set, and none when there is none.
    assert listitems.art_query() == ""
    listitems.forget_art_query()
    assert listitems.person_thumb("http://s", {"Id": "p1"}) == ""
