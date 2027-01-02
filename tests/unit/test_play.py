from urllib.parse import parse_qsl

import pytest

from kofin.core.http import JellyfinError
from kofin.plugin import play
from kofin.plugin.router import dispatch
from tests.unit.fakes import FakeApi


@pytest.fixture(autouse=True)
def stop_flag(monkeypatch):
    """The play route's stop check, lowered unless a test raises it.

    Kodistubs' Monitor answers True to abortRequested(), which would end every
    resolve here as one Kodi had stopped."""
    flag = {"raised": False}
    monkeypatch.setattr(play, "_stop_check", lambda: lambda: flag["raised"])
    return flag


SERVER = "http://s:8096"


def test_the_play_route_imports_no_pipeline_module():
    """A cold click pays every import the route makes, so the route's own
    source is read: its backend imports are the three the resolve needs,
    and nothing at module level. A fresh interpreter then imports those three, and the backend
    modules it loads are exactly the ones the resolve stands on; the
    serializer, the provider, the readback and the capability report are the
    pass's and stay out."""
    import ast
    import json
    import os
    import subprocess
    import sys

    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    source = open(os.path.join(root, "lib", "kofin", "plugin", "play.py")).read()
    tree = ast.parse(source)
    inside = {}
    for function in ast.walk(tree):
        if isinstance(function, ast.FunctionDef):
            for node in ast.walk(function):
                if isinstance(node, ast.ImportFrom):
                    inside[id(node)] = function.name
    backend = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith(
            "kofin.sync.backends.api"
        ):
            for alias in node.names:
                backend.add((node.module, alias.name, inside.get(id(node), "<module>")))
    assert backend == {
        ("kofin.sync.backends.api.paths", "key_from_url", "play"),
        ("kofin.sync.backends.api.store", "namespace", "play"),
        ("kofin.sync.backends.api.identity", "native_id_for", "play"),
        ("kofin.sync.backends.api.identity", "current_store", "catalogue_item"),
    }

    script = (
        "import json, sys\n"
        "import kofin.plugin.play\n"
        "from kofin.sync.backends.api.paths import key_from_url\n"
        "from kofin.sync.backends.api.store import namespace\n"
        "from kofin.sync.backends.api.identity import native_id_for\n"
        "print(json.dumps(sorted("
        "m for m in sys.modules if m.startswith('kofin.sync.backends.api'))))\n"
    )
    env = dict(os.environ, PYTHONPATH=os.path.join(root, "lib"))
    out = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=True,
        env=env,
    )
    assert set(json.loads(out.stdout)) == {
        "kofin.sync.backends.api",
        "kofin.sync.backends.api.identity",
        "kofin.sync.backends.api.kinds",
        "kofin.sync.backends.api.paths",
        "kofin.sync.backends.api.records",
        "kofin.sync.backends.api.store",
    }


def test_stream_url_direct_video():
    url, method = play.stream_url(
        SERVER,
        {"Type": "Movie", "Id": "m1"},
        {"Id": "src1", "SupportsDirectStream": True, "Container": "mkv"},
        "dev1",
        "ps1",
    )
    assert method == "DirectStream"
    assert url == (
        "http://s:8096/Videos/m1/stream.mkv"
        "?static=true&mediaSourceId=src1&deviceId=dev1&playSessionId=ps1"
    )


def test_stream_url_audio_kind_and_multi_container():
    url, method = play.stream_url(
        SERVER,
        {"Type": "Audio", "Id": "a1"},
        {"Id": "src1", "SupportsDirectPlay": True, "Container": "flac,ogg"},
        "dev1",
        "ps1",
    )
    assert url.startswith("http://s:8096/Audio/a1/stream.flac?")
    assert method == "DirectStream"


def test_stream_url_an_audiobook_streams_as_audio():
    url, _method = play.stream_url(
        SERVER,
        {"Type": "AudioBook", "Id": "b1"},
        {"Id": "src1", "SupportsDirectPlay": True, "Container": "m4b"},
        "dev1",
        "ps1",
    )
    assert url.startswith("http://s:8096/Audio/b1/stream.m4b?")


def test_stream_url_transcode():
    url, method = play.stream_url(
        SERVER,
        {"Type": "Movie", "Id": "m1"},
        {"Id": "src1", "TranscodingUrl": "/videos/m1/master.m3u8?x=1"},
        "dev1",
        "ps1",
    )
    assert method == "Transcode"
    assert url == "http://s:8096/videos/m1/master.m3u8?x=1"


def test_stream_url_remux_still_reports_transcode():
    # Every stream off the transcoding endpoint reports as Transcode, remux
    # included — matching pvr.kofin and jellyfin-kodi. The dashboard takes its
    # remux wording from the server's TranscodingInfo, not from this value.
    _, method = play.stream_url(
        SERVER,
        {"Type": "Movie", "Id": "m1"},
        {
            "Id": "src1",
            "TranscodingUrl": (
                "/videos/m1/master.m3u8?VideoCodec=av1"
                "&TranscodeReasons=DirectPlayError"
            ),
        },
        "d",
        "p",
    )
    assert method == "Transcode"


def test_stream_url_unplayable_raises():
    with pytest.raises(JellyfinError):
        play.stream_url(SERVER, {"Id": "m1"}, {"Id": "s"}, "d", "p")


def test_stream_url_live_channel_never_takes_the_static_branch():
    # A live channel's source claims SupportsDirectPlay, but
    # /stream?static=true of an infinite stream hands the demuxer a download
    # that never begins. The opened live stream's TranscodingUrl is the stream
    # that plays.
    url, method = play.stream_url(
        SERVER,
        {"Type": "TvChannel", "Id": "c1"},
        {
            "Id": "src1",
            "SupportsDirectPlay": True,
            "IsInfiniteStream": True,
            "TranscodingUrl": "/videos/c1/live.m3u8?x=1",
        },
        "dev1",
        "ps1",
    )
    assert method == "Transcode"
    assert url == "http://s:8096/videos/c1/live.m3u8?x=1"


def test_stream_url_recording_in_progress_takes_the_transcoding_url():
    # A recording still being written is infinite and may claim direct
    # streaming; the server's HLS is the stream that plays.
    url, method = play.stream_url(
        SERVER,
        {"Type": "Recording", "Id": "r1"},
        {
            "Id": "src1",
            "SupportsDirectStream": True,
            "IsInfiniteStream": True,
            "TranscodingUrl": "/videos/r1/master.m3u8?x=1",
        },
        "dev1",
        "ps1",
    )
    assert method == "Transcode"
    assert url == "http://s:8096/videos/r1/master.m3u8?x=1"


def test_stream_url_infinite_source_without_transcode_raises():
    # No static fallback for a live stream: failing loudly beats handing
    # Kodi a URL that times out at the demuxer half a minute later.
    with pytest.raises(JellyfinError):
        play.stream_url(
            SERVER,
            {"Type": "TvChannel", "Id": "c1"},
            {"Id": "src1", "SupportsDirectPlay": True, "IsInfiniteStream": True},
            "d",
            "p",
        )


BLURAY_ISO = {
    "Id": "src1",
    "VideoType": "Iso",
    "IsoType": "BluRay",
    "Container": "iso",
    "SupportsDirectPlay": False,
    "SupportsDirectStream": False,
    "TranscodingUrl": "/videos/m1/master.m3u8?x=1",
}


def test_stream_url_a_disc_image_is_handed_over_whole_as_iso():
    # The server answers an image it could not probe with a transcode its
    # ffmpeg cannot open; Kodi plays the image itself, as a disc, from an
    # .iso URL the server serves statically.
    url, method = play.stream_url(
        SERVER, {"Type": "Movie", "Id": "m1"}, BLURAY_ISO, "dev1", "ps1"
    )
    assert method == "DirectStream"
    assert url == (
        "http://s:8096/Videos/m1/stream.iso"
        "?static=true&mediaSourceId=src1&deviceId=dev1&playSessionId=ps1"
    )


def test_stream_url_a_probed_disc_image_is_still_named_iso():
    # A DVD image probes to the stream inside it; named after that, Kodi
    # demuxes the raw image as one file instead of opening the disc.
    url, _method = play.stream_url(
        SERVER,
        {"Type": "Movie", "Id": "m1"},
        {
            "Id": "src1",
            "VideoType": "Iso",
            "IsoType": "Dvd",
            "Container": "mpeg",
            "SupportsDirectPlay": True,
        },
        "dev1",
        "ps1",
    )
    assert url.startswith("http://s:8096/Videos/m1/stream.iso?static=true&")


def test_stream_url_a_disc_image_asked_of_the_server_follows_playbackinfo():
    url, method = play.stream_url(
        SERVER,
        {"Type": "Movie", "Id": "m1"},
        BLURAY_ISO,
        "dev1",
        "ps1",
        server_stream=True,
    )
    assert method == "Transcode"
    assert url == "http://s:8096/videos/m1/master.m3u8?x=1"


def test_stream_url_server_stream_leaves_other_sources_alone():
    url, method = play.stream_url(
        SERVER,
        {"Type": "Movie", "Id": "m1"},
        {"Id": "src1", "SupportsDirectPlay": True, "Container": "mkv"},
        "dev1",
        "ps1",
        server_stream=True,
    )
    assert method == "DirectStream"
    assert url.startswith("http://s:8096/Videos/m1/stream.mkv?")


def test_scrub_previews_are_the_servers_tiles_for_the_source_played():
    """Kodi's scrub dialog (kontell/xbmc video/scrub-previews) steps through
    the server's trickplay tiles: the set for the source played, at the
    sharpest width that fits the dialog's preview."""

    class TileApi:
        def trickplay_tile_url(self, item_id, media_source_id, width, index):
            return "http://s/%s/%s/%d/%d" % (item_id, media_source_id, width, index)

    api = TileApi()
    item = {
        "Id": "m1",
        "Type": "Movie",
        "Trickplay": {
            "m1": {
                "320": {
                    "Width": 320,
                    "Height": 180,
                    "TileWidth": 10,
                    "TileHeight": 10,
                    "ThumbnailCount": 250,
                    "Interval": 10000,
                },
                "640": {
                    "Width": 640,
                    "Height": 360,
                    "TileWidth": 5,
                    "TileHeight": 5,
                    "ThumbnailCount": 250,
                    "Interval": 10000,
                },
            }
        },
    }
    source = {"Id": "m1"}
    assert play.scrub_previews(api, item, source, "DirectPlay") == (
        10000,
        320,
        180,
        10,
        10,
        ["http://s/m1/m1/320/0", "http://s/m1/m1/320/1", "http://s/m1/m1/320/2"],
        250,
    )
    assert play.scrub_previews(api, item, source, "DirectStream")
    # a transcode's stream is not what the server extracted from; another
    # source has its own set or none; nothing without a set
    assert play.scrub_previews(api, item, source, "Transcode") is None
    assert play.scrub_previews(api, item, {"Id": "m2"}, "DirectPlay") is None
    assert (
        play.scrub_previews(api, dict(item, Trickplay={}), source, "DirectPlay") is None
    )
    # only widths past the preview's: the smallest
    wide = {"Id": "m1", "Trickplay": {"m1": {"640": item["Trickplay"]["m1"]["640"]}}}
    assert play.scrub_previews(api, wide, source, "DirectPlay")[1] == 640


def test_a_video_hands_its_previews_to_the_tag(resume_env, monkeypatch):
    previews = (10000, 320, 180, 10, 10, ["http://s/0"], 100)
    handed = []
    resume_env["li"].tag.setScrubPreviews = lambda *args: handed.append(args)
    monkeypatch.setattr(play, "scrub_previews", lambda *args: previews)
    run_play({"id": "ep1"}, resume=False)
    assert handed == [previews]


def test_a_refused_set_of_previews_does_not_fail_the_resolve(resume_env, monkeypatch):
    def refuse(*args):
        raise TypeError("a count beyond the tiles")

    resume_env["li"].tag.setScrubPreviews = refuse
    monkeypatch.setattr(play, "scrub_previews", lambda *args: (1, 1, 1, 1, 1, ["t"], 1))
    run_play({"id": "ep1"}, resume=False)
    assert resume_env["resolved"] == [resume_env["li"]]


def test_a_song_gets_no_video_tag(resume_env):
    """Kodi creates the video tag on first use and classifies an item with one
    as video ahead of its music tag, so a song that got one goes to VideoPlayer
    and its music OSD and PAPlayer's tempo never see it."""
    asked = []
    li = resume_env["li"]
    li.getVideoInfoTag = lambda: asked.append(True) or li.tag
    resume_env["api"]._item = {
        "Id": "s1",
        "Type": "Audio",
        "Name": "A Song",
        "RunTimeTicks": 100,
    }
    run_play({"id": "s1"}, resume=False)
    assert resume_env["resolved"] == [li]
    assert not asked


def test_chapter_art_is_the_servers_images_on_a_direct_play():
    """Kodi 23's chapters dialog shows a playing item's chapter<n> art
    (kontell/xbmc #11): the server's image for each chapter it has one for,
    numbered from 1 as Kodi numbers chapters."""

    class ChapterApi:
        def chapter_image_url(self, item_id, index, tag, width):
            return "http://s/%s/%d/%s/%d" % (item_id, index, tag, width)

    api = ChapterApi()
    item = {
        "Id": "m1",
        "Type": "Movie",
        "Chapters": [{"ImageTag": "t0"}, {"Name": "no image"}, {"ImageTag": "t2"}],
    }
    source = {"Id": "m1"}
    assert play.chapter_art(api, item, source, "DirectPlay") == {
        "chapter1": "http://s/m1/0/t0/640",
        "chapter3": "http://s/m1/2/t2/640",
    }
    assert play.chapter_art(api, item, source, "DirectStream")
    # A transcode's stream has no chapters, a version's file need not have
    # the item's, and a song has none.
    assert play.chapter_art(api, item, source, "Transcode") == {}
    assert play.chapter_art(api, item, {"Id": "m2"}, "DirectPlay") == {}
    assert play.chapter_art(api, dict(item, Type="Audio"), source, "DirectPlay") == {}


def test_mime_for():
    assert play.mime_for({"Container": "mkv"}, "DirectStream") == "video/x-matroska"
    assert play.mime_for({"Container": "mkv,mp4"}, "DirectStream") == "video/x-matroska"
    assert play.mime_for({"Container": "anything"}, "Transcode") == play.HLS_MIME
    assert play.mime_for({"Container": "unknown"}, "DirectStream") == ""


def test_mime_for_a_disc_image_is_none():
    # The probed container is the stream inside the disc, not the image.
    image = {"VideoType": "Iso", "Container": "ts"}
    assert play.mime_for(image, "DirectStream") == ""
    assert play.mime_for(image, "Transcode") == play.HLS_MIME


def test_mime_for_http_transcode_is_not_hls():
    # The music transcoding profile is plain http; calling its stream an HLS
    # playlist makes Kodi parse the audio as m3u8.
    source = {
        "Container": "flac",
        "TranscodingSubProtocol": "http",
        "TranscodingContainer": "opus",
    }
    assert play.mime_for(source, "Transcode") == "audio/ogg"
    assert play.mime_for(dict(source, TranscodingContainer="mp3"), "Transcode") == (
        "audio/mpeg"
    )
    # An hls sub-protocol, or none at all, still means HLS.
    assert play.mime_for(dict(source, TranscodingSubProtocol="hls"), "Transcode") == (
        play.HLS_MIME
    )


def test_rewrite_bitrates_replaces_server_values():
    url = (
        "http://s:8096/videos/m1/master.m3u8"
        "?PlaySessionId=abc&VideoBitrate=139616000&AudioBitrate=384000&api_key=k"
    )
    out = play.rewrite_bitrates(url, 10_000_000, 384)
    assert out.startswith("http://s:8096/videos/m1/master.m3u8?")
    # Opaque params survive untouched, in their original order.
    assert "PlaySessionId=abc" in out and "api_key=k" in out
    assert out.count("VideoBitrate=") == 1 and out.count("AudioBitrate=") == 1
    # audio = min(384k, budget/10) = 384k; video takes the rest.
    assert "AudioBitrate=384000" in out
    assert "VideoBitrate=9616000" in out


def test_rewrite_bitrates_small_budget_keeps_video_positive():
    # audio = min(384k, budget/10), so a small budget leaves video most of it.
    out = play.rewrite_bitrates("http://s/x?a=1", 500_000, 384)
    assert "AudioBitrate=50000" in out
    assert "VideoBitrate=450000" in out


def test_rewrite_bitrates_without_query_is_left_alone():
    assert play.rewrite_bitrates("http://s/x", 500_000, 384) == "http://s/x"


def test_deny_video_stream_copy_states_the_intent():
    url = "http://s:8096/videos/m1/master.m3u8?PlaySessionId=abc&VideoBitrate=1"
    out = play.deny_video_stream_copy(url)
    assert out.startswith("http://s:8096/videos/m1/master.m3u8?")
    assert "PlaySessionId=abc" in out and "VideoBitrate=1" in out
    assert out.endswith("&allowVideoStreamCopy=false")


def test_deny_video_stream_copy_replaces_a_server_supplied_value():
    out = play.deny_video_stream_copy("http://s/x?a=1&allowVideoStreamCopy=true&b=2")
    assert out.count("allowVideoStreamCopy=") == 1
    assert "allowVideoStreamCopy=false" in out
    assert "a=1" in out and "b=2" in out


def test_deny_video_stream_copy_without_query_is_left_alone():
    assert play.deny_video_stream_copy("http://s/x") == "http://s/x"


def test_deny_audio_stream_copy_states_the_intent():
    url = "http://s:8096/videos/m1/master.m3u8?PlaySessionId=abc&AudioBitrate=1"
    out = play.deny_audio_stream_copy(url)
    assert "PlaySessionId=abc" in out and "AudioBitrate=1" in out
    assert out.endswith("&allowAudioStreamCopy=false")


def test_deny_audio_stream_copy_replaces_a_server_supplied_value():
    out = play.deny_audio_stream_copy("http://s/x?a=1&allowAudioStreamCopy=true&b=2")
    assert out.count("allowAudioStreamCopy=") == 1
    assert "allowAudioStreamCopy=false" in out


def test_stream_index_param_parsing():
    # -1 is meaningful — it is how "no subtitle" is stated, as distinct from
    # omitting the parameter and letting the Jellyfin profile choose.
    assert play._stream_index("-1") == -1
    assert play._stream_index("3") == 3
    assert play._stream_index(None) is None
    assert play._stream_index("") is None
    assert play._stream_index("junk") is None


def test_play_state_payload():
    item = {"Id": "m1", "Type": "Movie", "RunTimeTicks": 100}
    source = {
        "Id": "src1",
        "RunTimeTicks": 200,
        "DefaultAudioStreamIndex": 1,
        "DefaultSubtitleStreamIndex": 3,
    }
    payload = play.play_state(
        item, source, "http://u", "DirectStream", "ps", "dev", 12.5
    )
    assert payload["Runtime"] == 200
    assert payload["AudioStreamIndex"] == 1
    assert payload["CurrentPosition"] == 12.5
    assert payload["Path"] == "http://u"


def test_play_state_carries_series_id():
    item = {"Id": "e1", "Type": "Episode", "SeriesId": "show9"}
    payload = play.play_state(item, {}, "http://u", "DirectStream", "ps", "dev", 0)
    assert payload["SeriesId"] == "show9"


def test_prefetch_segments_warm_path(monkeypatch):
    monkeypatch.setattr("kofin.core.settings.get_bool", lambda sid: True)
    api = FakeApi(
        media_segments={
            "Items": [{"Type": "Intro", "StartTicks": 0, "EndTicks": 300_000_000}]
        }
    )
    segments = play.prefetch_segments(api, {"Id": "e1", "Type": "Episode"})
    assert segments == [{"Type": "Introduction", "Start": 0.0, "End": 30.0}]


def test_prefetch_segments_asks_for_the_version_that_plays(monkeypatch):
    monkeypatch.setattr("kofin.core.settings.get_bool", lambda sid: True)
    api = FakeApi(media_segments={"Items": []})
    play.prefetch_segments(api, {"Id": "e1", "Type": "Episode"}, "e1-uncensored")
    play.prefetch_segments(api, {"Id": "e1", "Type": "Episode"})
    assert api.args("media_segments") == [("e1-uncensored",), ("e1",)]


def test_prefetch_segments_skips_non_video_and_disabled(monkeypatch):
    monkeypatch.setattr("kofin.core.settings.get_bool", lambda sid: True)
    api = FakeApi(media_segments={"Items": []})
    assert play.prefetch_segments(api, {"Id": "a1", "Type": "Audio"}) == []
    assert api.calls == []

    monkeypatch.setattr("kofin.core.settings.get_bool", lambda sid: False)
    assert play.prefetch_segments(api, {"Id": "e1", "Type": "Episode"}) == []
    assert api.calls == []


def test_prefetch_segments_failure_defers_to_service(monkeypatch):
    monkeypatch.setattr("kofin.core.settings.get_bool", lambda sid: True)
    api = FakeApi(media_segments=JellyfinError("segments down"))
    assert play.prefetch_segments(api, {"Id": "e1", "Type": "Episode"}) is None


def test_router_parses_resume_argument(monkeypatch):
    seen = {}

    def fake_play(request):
        seen["resume"] = request.resume

    monkeypatch.setattr(
        "kofin.plugin.router._resolve", lambda mode: {"play": fake_play}.get(mode)
    )
    dispatch(["plugin://x/", "7", "?mode=play&id=1", "resume:true"])
    assert seen["resume"] is True
    dispatch(["plugin://x/", "7", "?mode=play&id=1", "resume:false"])
    assert seen["resume"] is False
    dispatch(["plugin://x/", "7", "?mode=play&id=1"])
    assert seen["resume"] is False


def test_choose_bitrate_single_bypasses_dialog(monkeypatch):
    from kofin.plugin import context

    class ExplodingDialog:
        def select(self, *args):
            raise AssertionError("dialog should be bypassed")

    monkeypatch.setattr("xbmcgui.Dialog", ExplodingDialog)
    assert context.choose_bitrate(["10"]) == "10"


def test_choose_bitrate_multi_uses_dialog(monkeypatch):
    from kofin.plugin import context

    class PickSecond:
        def select(self, heading, labels):
            assert labels == ["3 Mbit/s", "10 Mbit/s", "20 Mbit/s"]
            return 1

    monkeypatch.setattr("xbmcgui.Dialog", PickSecond)
    monkeypatch.setattr(
        "kofin.core.settings.localized", lambda sid: "Play with transcoding"
    )
    assert context.choose_bitrate(["3", "10", "20"]) == "10"


def test_choose_bitrate_cancel_and_garbage(monkeypatch):
    from kofin.plugin import context

    class Cancel:
        def select(self, heading, labels):
            return -1

    monkeypatch.setattr("xbmcgui.Dialog", Cancel)
    monkeypatch.setattr("kofin.core.settings.localized", lambda sid: "x")
    assert context.choose_bitrate(["3", "10"]) is None
    # No usable bitrate means nothing to offer; addon.xml hides the item, so
    # inventing a default would transcode at a rate the user never picked.
    assert context.choose_bitrate(["junk", "-5"]) is None
    assert context.choose_bitrate([]) is None


def test_choose_bitrate_source_and_fractional(monkeypatch):
    from kofin.plugin import context

    captured = {}

    class PickFirst:
        def select(self, heading, labels):
            captured["labels"] = labels
            return 0

    monkeypatch.setattr("xbmcgui.Dialog", PickFirst)
    monkeypatch.setattr(
        "kofin.core.settings.localized",
        lambda sid: "Default" if sid == 30206 else "Play with transcoding",
    )
    # 0 is no override, and a fractional rate is a valid token.
    assert context.choose_bitrate(["0", "0.5", "10"]) == "0"
    assert captured["labels"] == ["Default", "0.5 Mbit/s", "10 Mbit/s"]


def test_choose_bitrate_single_source_bypasses_dialog(monkeypatch):
    from kofin.plugin import context

    class ExplodingDialog:
        def select(self, *args):
            raise AssertionError("dialog should be bypassed")

    monkeypatch.setattr("xbmcgui.Dialog", ExplodingDialog)
    assert context.choose_bitrate(["0"]) == "0"


# --- the resolved item's resume point ----------------------------------------
#
# A resume point on the resolved item overrides the choice the user made at
# Kodi's prompt, and cannot be cleared once stamped — so the play route builds
# the item with the position it resolved, and 0 builds it without one.


class ResumeTagRecorder:
    def __init__(self):
        self.resume_point = None
        self.dbid = None

    def setResumePoint(self, time, totaltime=0.0):
        self.resume_point = time

    def setDbId(self, dbid, *args):
        self.dbid = dbid


class ResumeListItem:
    def __init__(self):
        self.tag = ResumeTagRecorder()
        self.path = ""
        self.props = {}

    def setProperty(self, key, value):
        self.props[key] = value

    def getVideoInfoTag(self):
        return self.tag

    def getMusicInfoTag(self):
        return self.tag

    def setPath(self, path):
        self.path = path

    def setMimeType(self, mime):
        pass

    def setContentLookup(self, lookup):
        pass

    def setSubtitles(self, subtitles):
        pass


class ResumeApi:
    server = "http://s:8096"

    def __init__(self, item):
        self._item = item
        self.start_ticks = []
        self.kwargs = []

    def item(self, item_id):
        return self._item

    def playback_info(self, item_id, profile, start_ticks=0, **kwargs):
        self.start_ticks.append(start_ticks)
        self.kwargs.append(kwargs)
        return {
            "MediaSources": [
                {
                    "Id": "src1",
                    "SupportsDirectStream": True,
                    "Container": "mkv",
                    "MediaStreams": [
                        {"Index": 1, "Type": "Audio", "Codec": "ac3"},
                        {
                            "Index": 2,
                            "Type": "Subtitle",
                            "Codec": "subrip",
                            "IsExternal": True,
                            "IsTextSubtitleStream": True,
                            "DeliveryMethod": "External",
                            "DeliveryUrl": "/subs/2.srt",
                        },
                    ],
                }
            ],
            "PlaySessionId": "ps1",
        }

    def media_segments(self, item_id):
        return {"Items": []}


@pytest.fixture
def resume_env(monkeypatch):
    from kofin.core import state
    from tests.unit.fakes import FakeAddon, FakeWindow

    FakeAddon.store = {}
    FakeWindow.store = {}
    monkeypatch.setattr("xbmcaddon.Addon", FakeAddon)
    monkeypatch.setattr("xbmcgui.Window", FakeWindow)
    # No Kodi library row unless a test seeds one.
    monkeypatch.setattr(
        "kofin.core.kodirpc.resume_seconds", lambda kodi_id, media: None
    )

    episode = {
        "Id": "ep1",
        "Type": "Episode",
        "Name": "An Episode",
        "RunTimeTicks": 1500 * 10_000_000,
        "UserData": {"PlaybackPositionTicks": 600 * 10_000_000},
    }
    api = ResumeApi(episode)
    # play.py reads api.http to hand the transport to the subtitle fetch;
    # nothing here exercises subtitles, so any placeholder serves.
    api.http = None
    listitem = ResumeListItem()
    resolved = []

    class Creds:
        is_logged_in = True
        device_id = "dev1"
        server_address = "http://s"

        @classmethod
        def load(cls):
            return cls()

    wired = {}

    class ApiFactory:
        @staticmethod
        def for_plugin(creds, abort=None):
            wired["abort"] = abort
            return api

    built = {}

    def fake_build(item, server, resume_seconds=None):
        built["resume_seconds"] = resume_seconds
        return listitem

    monkeypatch.setattr(play, "Credentials", Creds)
    monkeypatch.setattr(play, "Api", ApiFactory)
    monkeypatch.setattr(play.listitems, "build", fake_build)
    monkeypatch.setattr(
        "xbmcplugin.setResolvedUrl", lambda h, ok, li: resolved.append(li)
    )

    state.clear_play_queue()
    return {
        "api": api,
        "li": listitem,
        "resolved": resolved,
        "addon": FakeAddon,
        "built": built,
        "wired": wired,
    }


def run_play(params, resume):
    from kofin.plugin.router import Request

    play.play(Request("plugin://x/", 1, params, resume))


def test_resume_true_starts_at_the_server_position(resume_env):
    run_play({"id": "ep1"}, resume=True)
    assert resume_env["api"].start_ticks == [600 * 10_000_000]
    assert resume_env["built"]["resume_seconds"] == 600.0


def test_play_from_beginning_builds_the_item_without_a_resume_point(resume_env):
    # resume:false is Kodi saying "Play from beginning", and build() would
    # otherwise stamp the server's resume point.
    run_play({"id": "ep1"}, resume=False)
    assert resume_env["api"].start_ticks == [0]
    assert resume_env["built"]["resume_seconds"] == 0.0


def test_play_next_start_overrides_a_resume_prompt(resume_env):
    run_play({"id": "ep1", "fromstart": "1"}, resume=True)
    assert resume_env["api"].start_ticks == [0]
    assert resume_env["built"]["resume_seconds"] == 0.0


def test_explicit_start_ticks_wins_and_is_exact(resume_env):
    # A SyncPlay group start says exactly where the group timeline is; the
    # resume offset must not shift it.
    resume_env["addon"].store["resumeJumpBack"] = "-10"
    run_play({"id": "ep1", "startticks": str(300 * 10_000_000)}, resume=True)
    assert resume_env["api"].start_ticks == [300 * 10_000_000]
    assert resume_env["built"]["resume_seconds"] == 300.0


def test_resume_start_carries_the_offset(resume_env):
    resume_env["addon"].store["resumeJumpBack"] = "-10"
    run_play({"id": "ep1"}, resume=True)
    assert resume_env["api"].start_ticks == [590 * 10_000_000]
    assert resume_env["built"]["resume_seconds"] == 590.0


# Kodi seeks a library item to the bookmark in its own database and ignores
# what the resolved item says, so for a library row that bookmark, taken
# verbatim, is the start position.


def test_library_resume_starts_at_kodis_own_bookmark(resume_env, monkeypatch):
    resume_env["addon"].store["resumeJumpBack"] = "-10"
    monkeypatch.setattr(
        "kofin.sync.backends.api.identity.native_id_for", lambda item_id, media: 8956
    )
    monkeypatch.setattr(
        "kofin.core.kodirpc.resume_seconds", lambda kodi_id, media: 200.0
    )
    run_play({"id": "ep1", "dbid": "8956"}, resume=True)
    # 200, not 590 or 190: Kodi seeks to its own bookmark, whatever the
    # server's position or the offset.
    assert resume_env["api"].start_ticks == [200 * 10_000_000]
    assert resume_env["built"]["resume_seconds"] == 200.0


def test_a_listing_resume_of_a_synced_item_starts_where_the_listing_said(
    resume_env, monkeypatch
):
    """A kofin listing's row advertises the server's position with the
    offset, and Kodi resumes it at the resolved item's point: the item being
    synced, with a bookmark in Kodi's row, changes neither."""

    def explode(kodi_id, media):  # pragma: no cover - must not be reached
        raise AssertionError("a listing's play does not resume at Kodi's bookmark")

    resume_env["addon"].store["resumeJumpBack"] = "-10"
    monkeypatch.setattr(
        "kofin.sync.backends.api.identity.native_id_for", lambda item_id, media: 8956
    )
    monkeypatch.setattr("kofin.core.kodirpc.resume_seconds", explode)
    run_play({"id": "ep1"}, resume=True)
    assert resume_env["api"].start_ticks == [590 * 10_000_000]
    assert resume_env["built"]["resume_seconds"] == 590.0
    # Still linked to the library row it plays.
    assert resume_env["li"].tag.dbid == 8956


def test_a_library_url_resumes_at_kodis_bookmark(resume_env, monkeypatch):
    """A library row's URL is the provider's and carries no dbid: the play
    route finds the row by the item, and Kodi seeks to its bookmark."""
    from kofin.plugin.router import Request
    from kofin.sync.backends.api import paths
    from kofin.sync.backends.api.store import namespace

    monkeypatch.setattr(play.Credentials, "server_id", "srv", raising=False)
    monkeypatch.setattr(play.Credentials, "user_id", "usr", raising=False)
    resume_env["addon"].store["resumeJumpBack"] = "-10"
    monkeypatch.setattr(
        "kofin.sync.backends.api.identity.native_id_for", lambda item_id, media: 8956
    )
    monkeypatch.setattr(
        "kofin.core.kodirpc.resume_seconds", lambda kodi_id, media: 200.0
    )
    folder = paths.show_dir(namespace("srv", "usr"), "f" * 32, "show1")

    play.play(Request(folder, 1, {"mode": "play", "id": "ep1"}, True))

    assert resume_env["api"].start_ticks == [200 * 10_000_000]
    assert resume_env["built"]["resume_seconds"] == 200.0


def test_library_resume_honours_a_cleared_bookmark(resume_env, monkeypatch):
    # Kodi will start at 0 whatever the server thinks; saying otherwise reports
    # a position nothing is at.
    monkeypatch.setattr(
        "kofin.sync.backends.api.identity.native_id_for", lambda item_id, media: 8956
    )
    monkeypatch.setattr("kofin.core.kodirpc.resume_seconds", lambda kodi_id, media: 0.0)
    run_play({"id": "ep1", "dbid": "8956"}, resume=True)
    assert resume_env["api"].start_ticks == [0]
    assert resume_env["built"]["resume_seconds"] == 0.0


def test_pick_media_source_prefers_matching_id():
    sources = [{"Id": "a"}, {"Id": "b"}, {"Id": "c"}]
    assert play.pick_media_source(sources, "b")["Id"] == "b"
    assert play.pick_media_source(sources, None)["Id"] == "a"
    assert play.pick_media_source(sources, "")["Id"] == "a"
    assert play.pick_media_source(sources, "missing")["Id"] == "a"


def test_play_mediasourceid_selects_that_source(resume_env, monkeypatch):
    """Version library rows pass mediasourceid; play must use that source."""
    resume_env["api"].playback_info = lambda *a, **k: {
        "MediaSources": [
            {
                "Id": "src-primary",
                "SupportsDirectStream": True,
                "Container": "mkv",
            },
            {
                "Id": "src-dc",
                "SupportsDirectStream": True,
                "Container": "mkv",
            },
        ],
        "PlaySessionId": "ps1",
    }
    chosen = []

    def capture_stream_url(server, item, source, device_id, play_session_id, **_):
        chosen.append(source.get("Id"))
        return ("http://s/stream", "DirectStream")

    monkeypatch.setattr(play, "stream_url", capture_stream_url)
    run_play({"id": "ep1", "mediasourceid": "src-dc"}, resume=False)
    assert chosen == ["src-dc"]


def test_play_without_mediasourceid_uses_first_source(resume_env, monkeypatch):
    resume_env["api"].playback_info = lambda *a, **k: {
        "MediaSources": [
            {"Id": "src-primary", "SupportsDirectStream": True, "Container": "mkv"},
            {"Id": "src-dc", "SupportsDirectStream": True, "Container": "mkv"},
        ],
        "PlaySessionId": "ps1",
    }
    chosen = []

    def capture_stream_url(server, item, source, device_id, play_session_id, **_):
        chosen.append(source.get("Id"))
        return ("http://s/stream", "DirectStream")

    monkeypatch.setattr(play, "stream_url", capture_stream_url)
    run_play({"id": "ep1"}, resume=False)
    assert chosen == ["src-primary"]


VERSIONS = [
    {"Id": "src-hd", "Name": "1080p", "SupportsDirectStream": True, "Container": "mkv"},
    {
        "Id": "src-uhd",
        "Name": "2160p",
        "SupportsDirectStream": True,
        "Container": "mkv",
    },
]


@pytest.fixture
def versions_env(resume_env, monkeypatch):
    """A movie with two versions on a Kodi without video_versions; the
    dialog answers from ``dialog.select_answers``."""
    from tests.unit.fakes import FakeDialog

    api = resume_env["api"]
    api._item = {
        "Id": "m1",
        "Type": "Movie",
        "Name": "A Movie",
        "RunTimeTicks": 1500 * 10_000_000,
        "MediaSources": [dict(source) for source in VERSIONS],
    }
    asked = []

    def playback_info(item_id, profile, start_ticks=0, **kwargs):
        asked.append(kwargs.get("media_source_id"))
        return {
            "MediaSources": [dict(source) for source in VERSIONS],
            "PlaySessionId": "ps1",
        }

    api.playback_info = playback_info
    played = []

    def capture_stream_url(server, item, source, device_id, play_session_id, **_):
        played.append(source.get("Id"))
        return ("http://s/stream", "DirectStream")

    monkeypatch.setattr(play, "stream_url", capture_stream_url)
    features = set()
    monkeypatch.setattr(
        "kofin.sync.backends.api.capabilities.has", lambda name: name in features
    )
    monkeypatch.setattr("xbmc.getLocalizedString", lambda string_id: "#%d" % string_id)
    dialog = FakeDialog()
    monkeypatch.setattr("xbmcgui.Dialog", lambda: dialog)
    toasts = []
    monkeypatch.setattr(play.toast, "show", lambda *a, **k: toasts.append(a))
    outcomes = []
    monkeypatch.setattr(
        "xbmcplugin.setResolvedUrl", lambda h, ok, li: outcomes.append(ok)
    )
    return {
        "api": api,
        "asked": asked,
        "played": played,
        "features": features,
        "dialog": dialog,
        "toasts": toasts,
        "outcomes": outcomes,
    }


def test_a_movie_kodi_has_no_versions_of_asks_which_to_play(versions_env):
    versions_env["dialog"].select_answers = [1]
    run_play({"id": "m1"}, resume=False)
    assert versions_env["dialog"].selects == [("#40000", ["1080p", "2160p"], 0)]
    # The pick is named to the server and played.
    assert versions_env["asked"] == ["src-uhd"]
    assert versions_env["played"] == ["src-uhd"]
    assert versions_env["outcomes"] == [True]
    claimed = play.state.claim_play_item("http://s/stream")
    assert claimed is not None and claimed["MediaSourceName"] == "2160p"
    assert claimed["Streams"]["Request"]["mediasourceid"] == "src-uhd"


def test_the_picked_version_brings_its_own_segments(versions_env, monkeypatch):
    fetched = []
    monkeypatch.setattr(
        play,
        "prefetch_segments",
        lambda api, item, source_id="": fetched.append(source_id) or [],
    )
    versions_env["dialog"].select_answers = [1]
    run_play({"id": "m1"}, resume=False)
    assert fetched == ["src-uhd"]
    claimed = play.state.claim_play_item("http://s/stream")
    assert claimed is not None and claimed["Segments"] == []


def test_a_play_without_versions_fetches_the_items_segments(versions_env, monkeypatch):
    fetched = []
    monkeypatch.setattr(
        play,
        "prefetch_segments",
        lambda api, item, source_id="": fetched.append(source_id) or [],
    )
    versions_env["features"].add("video_versions")
    run_play({"id": "m1"}, resume=False)
    assert fetched == ["m1"]


def test_a_cancelled_version_choice_plays_nothing_and_reports_no_error(versions_env):
    versions_env["dialog"].select_answers = [-1]
    run_play({"id": "m1"}, resume=False)
    assert versions_env["asked"] == []
    assert versions_env["outcomes"] == [False]
    assert versions_env["toasts"] == []


def test_a_kodi_with_video_versions_asks_nothing_for_a_movie(versions_env):
    versions_env["features"].add("video_versions")
    run_play({"id": "m1"}, resume=False)
    assert versions_env["dialog"].selects == []
    assert versions_env["asked"] == [None]
    assert versions_env["played"] == ["src-hd"]


@pytest.mark.parametrize("kind", ["Episode", "MusicVideo"])
def test_an_episode_or_a_music_video_asks_on_every_kodi(versions_env, kind):
    """Kodi groups versions of a movie alone."""
    versions_env["features"].add("video_versions")
    versions_env["api"]._item["Type"] = kind
    versions_env["dialog"].select_answers = [0]
    run_play({"id": "m1"}, resume=False)
    assert len(versions_env["dialog"].selects) == 1
    assert versions_env["asked"] == ["src-hd"]


def test_other_kinds_with_several_sources_ask_nothing(versions_env):
    versions_env["api"]._item["Type"] = "Video"
    run_play({"id": "m1"}, resume=False)
    assert versions_env["dialog"].selects == []
    assert versions_env["asked"] == [None]


def test_a_single_version_asks_nothing(versions_env):
    versions_env["api"]._item["MediaSources"] = [dict(VERSIONS[0])]
    run_play({"id": "m1"}, resume=False)
    assert versions_env["dialog"].selects == []


def test_a_play_that_names_its_source_asks_nothing(versions_env):
    run_play({"id": "m1", "mediasourceid": "src-uhd"}, resume=False)
    assert versions_env["dialog"].selects == []
    assert versions_env["asked"] == ["src-uhd"]


def test_an_unattended_play_takes_the_default_without_asking(versions_env):
    run_play({"id": "m1", "unattended": "1"}, resume=False)
    assert versions_env["dialog"].selects == []
    assert versions_env["asked"] == [None]
    assert versions_env["played"] == ["src-hd"]


def test_play_next_follows_the_playing_version_by_name(versions_env):
    versions_env["api"]._item["Type"] = "Episode"
    play.state.follow_version("m1", "2160P")
    run_play({"id": "m1"}, resume=False)
    assert versions_env["dialog"].selects == []
    assert versions_env["asked"] == ["src-uhd"]


def test_play_next_takes_the_default_when_no_version_has_the_name(versions_env):
    versions_env["api"]._item["Type"] = "Episode"
    play.state.follow_version("m1", "Greyscale")
    run_play({"id": "m1"}, resume=False)
    assert versions_env["dialog"].selects == []
    assert versions_env["asked"] == [None]


def test_a_hint_for_another_episode_still_asks(versions_env):
    versions_env["api"]._item["Type"] = "Episode"
    play.state.follow_version("other", "2160p")
    versions_env["dialog"].select_answers = [0]
    run_play({"id": "m1"}, resume=False)
    assert len(versions_env["dialog"].selects) == 1


def _row(item_id):
    """An item's library row, as Kodi queues it."""
    return (
        "plugin://plugin.video.kofin/native/key/library/musicvideos/?mode=play&id="
        + item_id
    )


@pytest.fixture
def queued(versions_env, monkeypatch):
    """Three clips in Kodi's video playlist, the item under test (``m1``) in
    the middle."""
    versions_env["api"]._item["Type"] = "MusicVideo"
    queue = VideoQueue([_row("a"), _row("m1"), _row("c")], 1)
    monkeypatch.setattr(play.xbmc, "PlayList", queue)
    versions_env["queue"] = queue
    return versions_env


@pytest.mark.parametrize("playing", ["a", "c"])
def test_a_step_of_the_queue_follows_the_version_without_asking(queued, playing):
    """Kodi resolves the next entry, or Previous's, while the service still
    holds the one that was playing."""
    play.state.set_playing_id(playing, "2160p")
    run_play({"id": "m1"}, resume=False)
    assert queued["dialog"].selects == []
    assert queued["asked"] == ["src-uhd"]


def test_repeat_all_steps_from_the_last_entry_to_the_first(queued):
    queued["queue"].entries.append(QueueEntry(_row("d")))
    queued["queue"].entries.append(queued["queue"].entries.pop(0))
    queued["queue"].position = 0
    assert play._entry_id(queued["queue"], 3) == "a"
    play.state.set_playing_id("a", "2160p")
    run_play({"id": "m1"}, resume=False)
    assert queued["dialog"].selects == []
    assert queued["asked"] == ["src-uhd"]


@pytest.mark.parametrize("version", ["", "Acoustic"])
def test_a_step_to_an_item_without_the_version_takes_its_default(queued, version):
    play.state.set_playing_id("a", version)
    run_play({"id": "m1"}, resume=False)
    assert queued["dialog"].selects == []
    assert queued["asked"] == [None]


@pytest.mark.parametrize(
    "playing, entries, position",
    [
        ("", ["a", "m1", "c"], 1),  # the viewer starts a queue in the middle
        ("z", ["a", "m1", "c"], 1),  # picked while something else plays
        ("m1", ["m1"], 0),  # picked again from its own row
        ("a", ["m1"], 0),  # picked from a listing while another plays
        ("a", ["a", "m1", "c"], -1),  # a play outside the playlist
        ("d", ["a", "m1", "c", "d", "e"], 1),  # picked out of the queue
    ],
)
def test_a_play_the_viewer_chose_asks(queued, playing, entries, position):
    queued["queue"].entries = [QueueEntry(_row(entry)) for entry in entries]
    queued["queue"].position = position
    if playing:
        play.state.set_playing_id(playing, "2160p")
    queued["dialog"].select_answers = [0]
    run_play({"id": "m1"}, resume=False)
    assert len(queued["dialog"].selects) == 1
    assert queued["asked"] == ["src-hd"]


def test_a_downloaded_movie_plays_its_download_without_asking(
    versions_env, monkeypatch
):
    monkeypatch.setattr(play, "downloaded_file", lambda item_id: "/dl/m1.mkv")
    monkeypatch.setattr(
        play, "catalogue_item", lambda item_id: versions_env["api"]._item
    )
    run_play({"id": "m1"}, resume=False)
    assert versions_env["dialog"].selects == []
    assert versions_env["asked"] == []
    # The download is the first source, and Play Next follows it by name.
    claimed = play.state.claim_play_item("/dl/m1.mkv")
    assert claimed is not None and claimed["MediaSourceName"] == "1080p"


@pytest.mark.parametrize(
    "params, downloaded",
    [({"unattended": "1"}, False), ({"mediasourceid": "src-hd"}, False), ({}, True)],
)
def test_a_play_that_does_not_ask_still_spends_play_nexts_hint(
    versions_env, monkeypatch, params, downloaded
):
    versions_env["api"]._item["Type"] = "Episode"
    if downloaded:
        monkeypatch.setattr(play, "downloaded_file", lambda item_id: "/dl/m1.mkv")
        monkeypatch.setattr(
            play, "catalogue_item", lambda item_id: versions_env["api"]._item
        )
    play.state.follow_version("m1", "2160p")
    run_play(dict({"id": "m1"}, **params), resume=False)
    assert play.state.followed_version("m1") is None


def test_unreadable_row_falls_back_to_the_server_position(resume_env, monkeypatch):
    resume_env["addon"].store["resumeJumpBack"] = "-10"
    monkeypatch.setattr(
        "kofin.core.kodirpc.resume_seconds", lambda kodi_id, media: None
    )
    run_play({"id": "ep1", "dbid": "8956"}, resume=True)
    assert resume_env["api"].start_ticks == [590 * 10_000_000]


def test_non_library_resume_uses_the_server_position(resume_env, monkeypatch):
    # A plugin listing has no Kodi bookmark, so the resolved item's resume
    # point is the only one in play and the server's position is the answer.
    def explode(kodi_id, media):  # pragma: no cover - must not be reached
        raise AssertionError("no dbid, so no library row to read")

    resume_env["addon"].store["resumeJumpBack"] = "-10"
    monkeypatch.setattr("kofin.core.kodirpc.resume_seconds", explode)
    run_play({"id": "ep1"}, resume=True)
    assert resume_env["api"].start_ticks == [590 * 10_000_000]


# --- forcing the video re-encode through the whole play route -----------------


def _transcoding_source(resume_env, monkeypatch, **overrides):
    """Point the fake api at a transcode-only MediaSource."""
    api = resume_env["api"]

    def playback_info(item_id, profile, start_ticks=0, **kwargs):
        api.start_ticks.append(start_ticks)
        return {
            "MediaSources": [
                dict(
                    {
                        "Id": "src1",
                        "Bitrate": 2_231_688,
                        "TranscodingSubProtocol": "hls",
                        "TranscodingContainer": "ts",
                        "TranscodingUrl": (
                            "/videos/m1/master.m3u8?PlaySessionId=ps1"
                            "&VideoBitrate=2007688&AudioBitrate=224000"
                        ),
                    },
                    **overrides,
                )
            ],
            "PlaySessionId": "ps1",
        }

    monkeypatch.setattr(api, "playback_info", playback_info)
    return api


def test_a_disc_image_resolves_to_the_whole_image(resume_env, monkeypatch):
    _transcoding_source(resume_env, monkeypatch, VideoType="Iso", Container="iso")
    run_play({"id": "ep1"}, resume=False)
    assert resume_env["li"].path.startswith(
        "http://s:8096/Videos/ep1/stream.iso?static=true&"
    )


@pytest.mark.parametrize(
    "params, setting",
    [
        ({"transcode": "1", "bitrate": "3"}, None),
        ({}, "forceTranscode"),
        ({}, "forceRemux"),
    ],
)
def test_a_disc_image_asked_of_the_server_is_the_servers_stream(
    resume_env, monkeypatch, params, setting
):
    if setting:
        resume_env["addon"].store[setting] = "true"
    _transcoding_source(resume_env, monkeypatch, VideoType="Iso", Container="iso")
    run_play(dict({"id": "ep1"}, **params), resume=False)
    assert resume_env["li"].path.startswith("http://s:8096/videos/m1/master.m3u8?")


def test_forced_transcode_denies_the_video_stream_copy(resume_env, monkeypatch):
    """The context item's forced transcode must re-encode the video, or the
    server may copy the video and squeeze the audio."""
    _transcoding_source(resume_env, monkeypatch)
    run_play({"id": "ep1", "transcode": "1", "bitrate": "3"}, resume=False)
    assert "allowVideoStreamCopy=false" in resume_env["li"].path


def test_force_transcode_setting_denies_it_too(resume_env, monkeypatch):
    """Same for the Advanced-tab toggle."""
    resume_env["addon"].store["forceTranscode"] = "true"
    _transcoding_source(resume_env, monkeypatch)
    run_play({"id": "ep1"}, resume=False)
    assert "allowVideoStreamCopy=false" in resume_env["li"].path


def test_unforced_transcode_leaves_the_copy_decision_alone(resume_env, monkeypatch):
    """A transcode the server chose for itself is not a forced one: denying the
    copy there would re-encode video the profile was happy to stream."""
    _transcoding_source(resume_env, monkeypatch)
    run_play({"id": "ep1"}, resume=False)
    assert "allowVideoStreamCopy" not in resume_env["li"].path


def test_forced_transcode_spends_the_bitrate_the_user_picked(resume_env, monkeypatch):
    """The 3 Mbit/s pick is the budget, not a ceiling the source lowers.

    The source here reports 2,231,688: sized down to that, the video share
    would sit above the source's own video bitrate, and Jellyfin would copy
    the video.
    """
    _transcoding_source(resume_env, monkeypatch)
    run_play({"id": "ep1", "transcode": "1", "bitrate": "3"}, resume=False)
    path = resume_env["li"].path
    # audio = min(384k, 3 Mbit/s / 10) = 300k; video takes the rest.
    assert "VideoBitrate=2700000" in path
    assert "AudioBitrate=300000" in path


def test_forced_transcode_denies_the_audio_stream_copy(resume_env, monkeypatch):
    """Force transcode names the encode target and denies the audio copy so
    StreamBuilder cannot pin E-AC3 then encode it."""
    _transcoding_source(resume_env, monkeypatch)
    run_play({"id": "ep1", "transcode": "1", "bitrate": "3"}, resume=False)
    path = resume_env["li"].path
    assert "enableAutoStreamCopy" not in path
    assert "allowAudioStreamCopy=false" in path


def test_force_remux_does_not_rewrite_or_deny_copy(resume_env, monkeypatch):
    resume_env["addon"].store["forceRemux"] = "true"
    resume_env["addon"].store["maxStreamingBitrate"] = "3"
    _transcoding_source(resume_env, monkeypatch)
    run_play({"id": "ep1"}, resume=False)
    path = resume_env["li"].path
    assert "allowVideoStreamCopy" not in path
    assert "allowAudioStreamCopy" not in path
    # Server's own figures stand — remux does not split the cap onto the URL.
    assert "VideoBitrate=2007688" in path
    assert "AudioBitrate=224000" in path


def test_uncapped_forced_transcode_leaves_the_server_to_size_it(
    resume_env, monkeypatch
):
    """ "Source (original) bitrate" and an unset cap send no bitrates at all:
    with nothing to split, the server's own reservation stands and only the
    copy denial is added."""
    _transcoding_source(resume_env, monkeypatch)
    resume_env["addon"].store["forceTranscode"] = "true"
    run_play({"id": "ep1"}, resume=False)
    path = resume_env["li"].path
    # Untouched, exactly as the server wrote them.
    assert "VideoBitrate=2007688" in path
    assert "AudioBitrate=224000" in path
    assert "allowVideoStreamCopy=false" in path


def test_music_transcode_is_not_touched(resume_env, monkeypatch):
    """The flag is meaningless on the music transcoding profile, which has no
    video stream and its own bitrate."""
    resume_env["addon"].store["forceTranscode"] = "true"
    api = _transcoding_source(resume_env, monkeypatch)
    api._item = {"Id": "s1", "Type": "Audio", "Name": "A Song", "RunTimeTicks": 100}
    run_play({"id": "s1"}, resume=False)
    assert "allowVideoStreamCopy" not in resume_env["li"].path


# --- stream selection ---------------------------------------------------------
#
# The indices only bind when MediaSourceId travels with them: a PlaybackInfo
# carrying AudioStreamIndex and no source id answers with the server's own
# default and no error.


def test_stream_indices_travel_with_the_source_id(resume_env):
    run_play(
        {
            "id": "ep1",
            "mediasourceid": "src1",
            "audioindex": "3",
            "subtitleindex": "-1",
        },
        resume=False,
    )
    sent = resume_env["api"].kwargs[0]
    assert sent["media_source_id"] == "src1"
    assert sent["audio_index"] == 3
    assert sent["subtitle_index"] == -1


def test_a_plain_play_names_no_source_and_no_indices(resume_env):
    run_play({"id": "ep1"}, resume=False)
    sent = resume_env["api"].kwargs[0]
    assert sent["media_source_id"] is None
    assert sent["audio_index"] is None
    assert sent["subtitle_index"] is None


def test_play_state_carries_what_the_stream_menu_needs(resume_env, monkeypatch):
    from kofin.core import state

    monkeypatch.setattr(
        "kofin.sync.backends.api.identity.native_id_for", lambda item_id, media: 77
    )
    run_play({"id": "ep1", "dbid": "77"}, resume=False)
    queued = state.claim_play_item(resume_env["li"].path)
    published = queued["Streams"]
    # Summarized, not the raw MediaStreams: this rides a window property.
    assert [stream["Index"] for stream in published["MediaStreams"]] == [1, 2]
    # The sidecar attached, so the menu can map its Jellyfin index to a Kodi one.
    assert published["Attached"] == [2]
    # The originating params, so a restart reproduces this play method.
    assert published["Request"]["dbid"] == "77"


def test_burn_subtitles_withdraws_the_image_formats(resume_env, monkeypatch):
    from kofin.core import deviceprofile

    seen = {}
    original = deviceprofile.build

    def spy(config, **kwargs):
        seen.update(kwargs)
        return original(config, **kwargs)

    monkeypatch.setattr(play.deviceprofile, "build", spy)
    run_play({"id": "ep1", "burnsubs": "1"}, resume=False)
    assert seen["burn_subtitles"] is True

    profile = original(
        deviceprofile.ProfileConfig(), force_transcode=True, burn_subtitles=True
    )
    formats = {entry["Format"] for entry in profile["SubtitleProfiles"]}
    # Withdrawing the image formats is what makes the server answer Encode
    # for a PGS track instead of handing back the .sup.
    assert "pgssub" not in formats and "dvdsub" not in formats
    assert "srt" in formats


# --- a download beats the network, online too ---------------------------------
#
# A download leaves the library row on its plugin URL, so every play of a
# downloaded item reaches this route, a SyncPlay group start included.


@pytest.fixture
def downloaded_env(resume_env, monkeypatch):
    monkeypatch.setattr(play, "downloaded_file", lambda item_id: "/dl/ep1.mp4")
    return resume_env


def test_a_downloaded_item_plays_from_disk_online(downloaded_env):
    run_play({"id": "ep1"}, resume=True)
    # No PlaybackInfo at all: the resolve never asked the server for a stream.
    assert downloaded_env["api"].start_ticks == []
    assert downloaded_env["li"].path == "/dl/ep1.mp4"
    assert downloaded_env["resolved"] == [downloaded_env["li"]]


def test_the_downloaded_play_claims_the_playback(downloaded_env):
    """The claim is pushed here, not left to the service's back-fill.

    ``backfill_library_claim`` needs a Kodi database id off the
    ``Player.OnPlay`` announcement and a SyncPlay group start carries none, so
    without this the follower's playback would run unclaimed — no session, no
    reporting, no segment engine, no watched-to-end offer.
    """
    from kofin.core import state

    run_play({"id": "ep1"}, resume=False)
    queued = state.claim_play_item(downloaded_env["li"].path)
    assert queued["Id"] == "ep1"
    assert queued["Path"] == "/dl/ep1.mp4"
    assert queued["PlayMethod"] == "DirectPlay"
    assert queued["Name"] == "An Episode"
    assert queued["Runtime"] == 1500 * 10_000_000
    assert queued["DeviceId"] == "dev1"
    # No stream menu: the download's tracks are its own, so the server's
    # MediaStreams would describe a different file.
    assert "Streams" not in queued


def test_a_synced_download_plays_without_asking_the_server(downloaded_env, monkeypatch):
    """The catalogue's copy of the item is DTO enough: no item fetch, no
    PlaybackInfo, the file resolved and the play claimed with its name."""
    from kofin.core import state

    api = downloaded_env["api"]
    fetched = []
    original = api.item
    monkeypatch.setattr(
        api, "item", lambda item_id: fetched.append(item_id) or original(item_id)
    )
    monkeypatch.setattr(
        play,
        "catalogue_item",
        lambda item_id: {
            "Id": "ep1",
            "Type": "Episode",
            "Name": "An Episode",
            "RunTimeTicks": 1500 * 10_000_000,
            "UserData": {"PlaybackPositionTicks": 600 * 10_000_000},
        },
    )

    run_play({"id": "ep1"}, resume=True)

    assert fetched == []
    assert downloaded_env["li"].path == "/dl/ep1.mp4"
    assert downloaded_env["resolved"] == [downloaded_env["li"]]
    queued = state.claim_play_item("/dl/ep1.mp4")
    assert queued["Id"] == "ep1" and queued["Name"] == "An Episode"
    assert downloaded_env["built"]["resume_seconds"] == 600.0


def test_a_download_plays_when_the_item_fetch_fails(downloaded_env, monkeypatch):
    """A server that stopped answering, unnoticed yet: the fetch fails and
    the download plays on what its row knows, claimed."""
    from kofin.core import state
    from kofin.core.http import ServerUnreachable

    def refuse(item_id):
        raise ServerUnreachable("timed out")

    monkeypatch.setattr(downloaded_env["api"], "item", refuse)
    monkeypatch.setattr(play, "catalogue_item", lambda item_id: None)

    run_play({"id": "ep1"}, resume=False)

    assert downloaded_env["li"].path == "/dl/ep1.mp4"
    assert downloaded_env["resolved"] == [downloaded_env["li"]]
    queued = state.claim_play_item("/dl/ep1.mp4")
    assert queued["Id"] == "ep1" and queued["PlayMethod"] == "DirectPlay"


def test_a_failed_fetch_without_a_download_still_fails_the_play(
    downloaded_env, monkeypatch
):
    from kofin.core.http import ServerUnreachable

    def refuse(item_id):
        raise ServerUnreachable("timed out")

    monkeypatch.setattr(downloaded_env["api"], "item", refuse)
    monkeypatch.setattr(play, "downloaded_file", lambda item_id: None)
    toasts = []
    monkeypatch.setattr(play.toast, "show", lambda *a, **k: toasts.append(a[0]))

    run_play({"id": "ep1"}, resume=False)

    assert downloaded_env["li"].path != "/dl/ep1.mp4"
    assert toasts


def test_the_downloaded_play_starts_where_the_group_is(downloaded_env):
    """A group start states its position; the resolved item has to carry it,
    or the follower starts the file at zero."""
    from kofin.core import state

    run_play({"id": "ep1", "startticks": str(471 * 10_000_000)}, resume=False)
    assert downloaded_env["built"]["resume_seconds"] == 471.0
    assert state.claim_play_item(downloaded_env["li"].path)["CurrentPosition"] == 471.0


@pytest.mark.parametrize(
    "params",
    [
        {"transcode": "1"},
        {"bitrate": "3"},
        {"mediasourceid": "src1"},
        {"audioindex": "3"},
        {"subtitleindex": "-1"},
        {"burnsubs": "1"},
    ],
    ids=lambda params: next(iter(params)),
)
def test_a_request_naming_a_stream_still_streams(downloaded_env, params):
    """A download is one file with the tracks it was made with, so a request
    that names a source, a track or a bitrate goes to the server even with the
    file on disk — which is also what keeps the stream menu's restart
    resolving back to the server it was picked from."""
    run_play(dict(params, id="ep1"), resume=False)
    assert downloaded_env["api"].start_ticks != []
    assert downloaded_env["li"].path.startswith("http")


# --- offline behaviour --------------------------------------------------------


@pytest.fixture
def offline_env(tmp_path, monkeypatch):
    from tests.unit.fakes import FakeAddon, FakeWindow

    FakeAddon.store = {
        "isLoggedIn": "true",
        "accessToken": "t",
        "serverAddress": "http://s",
        "userId": "u",
        "downloadsPath": str(tmp_path / "dl"),
    }
    FakeWindow.store = {"kofin.online": "false"}  # a stated outage
    monkeypatch.setattr("xbmcaddon.Addon", FakeAddon)
    monkeypatch.setattr("xbmcgui.Window", FakeWindow)
    monkeypatch.setattr("xbmcvfs.exists", lambda p: True)
    monkeypatch.setattr("xbmcvfs.translatePath", lambda p: str(p))
    from kofin.sync import private as sync_db

    sync_db.reset_overrides()
    sync_db.set_path_override("kofin", str(tmp_path / "kofin.db"))
    yield tmp_path
    sync_db.reset_overrides()


def test_a_logged_out_play_says_so(monkeypatch):
    """Logged out, a play of a synced row fails with "Not logged in", not
    with a server that is said to be unreachable."""
    from kofin.plugin import play as play_module
    from kofin.plugin.router import Request

    class Creds:
        is_logged_in = False

        @classmethod
        def load(cls):
            return cls()

    monkeypatch.setattr(play_module, "Credentials", Creds)
    resolved, toasts = [], []
    monkeypatch.setattr(
        play_module.xbmcplugin,
        "setResolvedUrl",
        lambda handle, ok, li: resolved.append(ok),
    )
    monkeypatch.setattr(play_module.toast, "show", lambda *a, **k: toasts.append(a[0]))
    monkeypatch.setattr(play_module.settings, "localized", lambda sid: sid)

    play_module.play(Request("plugin://x", 1, {"id": "abc"}))

    assert resolved == [False]
    assert toasts == [30026]


def test_offline_refuses_an_item_that_is_not_downloaded(offline_env, monkeypatch):
    """Offline, an item that is not downloaded is refused before any
    transport is built."""
    from kofin.plugin import play as play_module
    from kofin.plugin.router import Request

    resolved = []
    toasts = []
    monkeypatch.setattr(
        play_module.xbmcplugin,
        "setResolvedUrl",
        lambda handle, ok, li: resolved.append(ok),
    )
    monkeypatch.setattr(play_module.toast, "show", lambda *a, **k: toasts.append(a[0]))
    built = []
    monkeypatch.setattr(
        "kofin.core.api.plugin_transport", lambda *_a, **_k: built.append(1)
    )

    play_module.play(Request("plugin://x", 1, {"id": "nope"}))

    assert resolved == [False]
    assert toasts and built == []  # no transport was ever built


def test_offline_plays_an_item_that_is_downloaded(offline_env, monkeypatch):
    """Offline, a downloaded item plays from its file, whether a library row,
    a kofin listing or a widget asks."""
    from kofin.downloads import store
    from kofin.plugin import play as play_module
    from kofin.plugin.router import Request

    media = offline_env / "dl" / "Movies" / "M (2019)"
    media.mkdir(parents=True)
    (media / "m.mkv").write_bytes(b"x")
    store.queue(store.Download(jellyfin_id="m1", media_type="movie", queued_at=1))
    store.claim()
    store.finish("m1", "Movies/M (2019)/m.mkv", "mkv", 1)

    # Kodistubs' ListItem.getPath() is hardcoded to "", so the path is
    # captured where it is handed over instead of read back.
    built = {}

    class RecordingListItem:
        def __init__(self, path="", **kwargs):
            built["path"] = path
            built["offscreen"] = kwargs.get("offscreen", False)

        def setContentLookup(self, value):
            pass

        def getVideoInfoTag(self):
            return type("Tag", (), {"setDbId": lambda self, dbid: None})()

    resolved = []
    monkeypatch.setattr(play_module.xbmcgui, "ListItem", RecordingListItem)
    monkeypatch.setattr(
        play_module.xbmcplugin,
        "setResolvedUrl",
        lambda handle, ok, li: resolved.append(ok),
    )
    monkeypatch.setattr("kofin.core.api.plugin_transport", lambda *_a, **_k: 1 / 0)

    play_module.play(Request("plugin://x", 1, {"id": "m1"}))

    assert resolved == [True]
    assert built["path"].endswith("Movies/M (2019)/m.mkv")
    # Made offscreen: on any other item each setter waits for Kodi's GUI.
    assert built["offscreen"] is True


def test_offline_a_synced_download_is_claimed(offline_env, monkeypatch):
    """Offline, the catalogue's copy claims the play as an online play of
    the download would, so the service reports it and parks what the
    server misses."""
    from kofin.core import state
    from kofin.plugin import play as play_module
    from kofin.plugin.router import Request

    _offline_download(offline_env)
    monkeypatch.setattr(
        play_module,
        "catalogue_item",
        lambda item_id: {"Id": "m1", "Type": "Movie", "Name": "M", "RunTimeTicks": 10},
    )
    built = {}
    monkeypatch.setattr(
        play_module.listitems,
        "build",
        lambda item, server, resume_seconds=None: built.setdefault(
            "li", play_module.xbmcgui.ListItem()
        ),
    )
    resolved = []
    monkeypatch.setattr(
        play_module.xbmcplugin, "setResolvedUrl", lambda h, ok, li: resolved.append(ok)
    )
    state.clear_play_queue()

    play_module.play(Request("plugin://x", 1, {"id": "m1"}))

    assert resolved == [True]
    path = offline_env / "dl" / "Movies" / "M (2019)" / "m.mkv"
    queued = state.claim_play_item(str(path))
    assert (
        queued is not None
        and queued["Id"] == "m1"
        and queued["PlayMethod"] == "DirectPlay"
    )


def _offline_download(offline_env, item_id="m1", media_type="movie"):
    from kofin.downloads import store

    media = offline_env / "dl" / "Movies" / "M (2019)"
    media.mkdir(parents=True)
    (media / "m.mkv").write_bytes(b"x")
    store.queue(store.Download(jellyfin_id=item_id, media_type=media_type, queued_at=1))
    store.claim()
    store.finish(item_id, "Movies/M (2019)/m.mkv", "mkv", 1)


def _stamp_play(play_module, monkeypatch, params, resume=False):
    stamped = []

    class Tag:
        def setDbId(self, dbid):
            pass

        def setResumePoint(self, position, total):
            stamped.append((position, total))

    class RecordingListItem:
        def __init__(self, path="", **kwargs):
            pass

        def setContentLookup(self, value):
            pass

        def getVideoInfoTag(self):
            return Tag()

    monkeypatch.setattr(play_module.xbmcgui, "ListItem", RecordingListItem)
    monkeypatch.setattr(
        play_module.xbmcplugin, "setResolvedUrl", lambda handle, ok, li: None
    )
    monkeypatch.setattr("kofin.core.api.plugin_transport", lambda *_a, **_k: 1 / 0)
    from kofin.plugin.router import Request

    play_module.play(Request("plugin://x", 1, params, resume))
    return stamped


def test_offline_resumes_from_kodis_own_bookmark(offline_env, monkeypatch):
    """Offline the server has no position to give. Kodi's own bookmark is
    reachable and is the number Kodi acts on, so the resolved item carries
    it."""
    from kofin.plugin import play as play_module

    _offline_download(offline_env)
    monkeypatch.setattr(
        play_module.kodirpc, "resume_point", lambda dbid, media: (120.0, 3600.0)
    )

    stamped = _stamp_play(
        play_module, monkeypatch, {"id": "m1", "dbid": "7"}, resume=True
    )
    assert stamped == [(120.0, 3600.0)]


def test_offline_play_from_beginning_stamps_nothing(offline_env, monkeypatch):
    """resume:false is Play from beginning, even when Kodi holds a bookmark."""
    from kofin.plugin import play as play_module

    _offline_download(offline_env)
    monkeypatch.setattr(
        play_module.kodirpc, "resume_point", lambda dbid, media: (120.0, 3600.0)
    )

    stamped = _stamp_play(
        play_module, monkeypatch, {"id": "m1", "dbid": "7"}, resume=False
    )
    assert stamped == []


def test_offline_zero_bookmark_stamps_nothing(offline_env, monkeypatch):
    """A resolved item must never carry a zero point, even on resume."""
    from kofin.plugin import play as play_module

    _offline_download(offline_env)
    monkeypatch.setattr(
        play_module.kodirpc, "resume_point", lambda dbid, media: (0.0, 3600.0)
    )

    stamped = _stamp_play(
        play_module, monkeypatch, {"id": "m1", "dbid": "7"}, resume=True
    )
    assert stamped == []


def test_offline_without_a_kodi_bookmark_stamps_nothing(offline_env, monkeypatch):
    """No row Kodi knows, or a media kind it keeps no resume for: the play
    starts from the beginning rather than at a guessed position."""
    from kofin.downloads import store
    from kofin.plugin import play as play_module
    from kofin.plugin.router import Request

    media = offline_env / "dl" / "Music" / "A"
    media.mkdir(parents=True)
    (media / "s.flac").write_bytes(b"x")
    store.queue(store.Download(jellyfin_id="s1", media_type="song", queued_at=1))
    store.claim()
    store.finish("s1", "Music/A/s.flac", "flac", 1)

    stamped = []

    class Tag:
        def setDbId(self, dbid):
            pass

        def setResumePoint(self, position, total):
            stamped.append((position, total))

    class RecordingListItem:
        def __init__(self, path="", **kwargs):
            pass

        def setContentLookup(self, value):
            pass

        def getVideoInfoTag(self):
            return Tag()

    monkeypatch.setattr(play_module.xbmcgui, "ListItem", RecordingListItem)
    monkeypatch.setattr(
        play_module.xbmcplugin, "setResolvedUrl", lambda handle, ok, li: None
    )
    monkeypatch.setattr("kofin.core.api.plugin_transport", lambda *_a, **_k: 1 / 0)

    play_module.play(Request("plugin://x", 1, {"id": "s1", "dbid": "7"}))

    assert stamped == []


def test_downloaded_file_answers_only_for_a_finished_download(offline_env):
    """None for every reason there is nothing to play, including a row whose
    file has gone from under it — the store is not proof the bytes are there."""
    from kofin.downloads import store
    from kofin.plugin import play as play_module

    assert play_module.downloaded_file("m1") is None  # no row at all

    store.queue(store.Download(jellyfin_id="m1", media_type="movie", queued_at=1))
    assert play_module.downloaded_file("m1") is None  # queued, not finished

    store.claim()
    media = offline_env / "dl" / "Movies" / "M (2019)"
    media.mkdir(parents=True)
    (media / "m.mkv").write_bytes(b"x")
    store.finish("m1", "Movies/M (2019)/m.mkv", "mkv", 1)
    assert play_module.downloaded_file("m1").endswith("Movies/M (2019)/m.mkv")

    (media / "m.mkv").unlink()
    assert play_module.downloaded_file("m1") is None  # the file went away


def test_downloaded_file_refuses_a_path_outside_the_folder(offline_env):
    from kofin.downloads import store
    from kofin.plugin import play as play_module

    (offline_env / "dl" / "Movies").mkdir(parents=True)  # the path resolves
    (offline_env / "outside.mkv").write_bytes(b"not kofin's")
    store.queue(store.Download(jellyfin_id="m1", media_type="movie", queued_at=1))
    store.claim()
    store.finish("m1", "Movies/../../outside.mkv", "mkv", 1)

    assert play_module.downloaded_file("m1") is None


def test_a_resolve_keeps_one_kofin_db_connection_for_its_interpreter(
    resume_env, monkeypatch
):
    """A kofin.db open is slow on a small device and a queue resolves every
    track, so the route pools its connections, as the provider does."""
    pooled = []
    monkeypatch.setattr(play.private, "pool_connections", pooled.append)
    run_play({"id": "ep1"}, resume=False)
    assert pooled == [True]
    assert resume_env["resolved"]


# --- live TV and recordings still being written: the server's HLS ----------


@pytest.fixture
def live_env(resume_env):
    api = resume_env["api"]
    api._item = {"Id": "c1", "Type": "TvChannel", "Name": "A Channel"}
    asked = []

    def playback_info(item_id, profile, start_ticks=0, **kwargs):
        asked.append(kwargs)
        return {
            "MediaSources": [
                {
                    "Id": "src1",
                    "IsInfiniteStream": True,
                    "SupportsDirectStream": True,
                    "TranscodingUrl": "/videos/c1/master.m3u8?x=1",
                    "TranscodingSubProtocol": "hls",
                }
            ],
            "PlaySessionId": "ps1",
        }

    api.playback_info = playback_info
    resume_env["asked"] = asked
    return resume_env


LIVE_URL = "http://s:8096/videos/c1/master.m3u8?x=1"


def _claim():
    from kofin.core import state

    return state.claim_play_item(LIVE_URL)


def test_a_channel_asks_the_server_for_its_hls(live_env):
    """Direct play would hand Kodi the provider's own stream, which its
    demuxer cannot seek; the server's live.m3u8 it can."""
    run_play({"id": "c1"}, resume=False)
    assert live_env["asked"][0]["enable_direct_play"] is False
    assert live_env["li"].path == LIVE_URL


def test_an_item_on_demand_may_play_direct(resume_env):
    run_play({"id": "ep1"}, resume=False)
    assert resume_env["api"].kwargs[0]["enable_direct_play"] is True


@pytest.mark.parametrize("in_group", [True, False], ids=["group", "alone"])
def test_a_live_play_is_realtime_through_kodis_own_demuxer(live_env, in_group):
    from kofin.core import state

    if in_group:
        state.publish_syncsession({"in_group": True})
    else:
        state.clear_syncsession()
    run_play({"id": "c1"}, resume=False)
    props = live_env["li"].props
    assert props.get("isrealtimestream") == "true"
    assert not any(key.startswith("inputstream") for key in props)
    assert _claim()["Live"] is True


def test_a_recording_still_being_written_plays_the_servers_hls(live_env):
    """Jellyfin marks its source infinite and never offers it direct play:
    it takes the transcoding URL, realtime, as a channel does. It is claimed
    as a recording, not live: its playlist starts where the recording does,
    so a group can seek and pulse it as pvr.kofin's claim of it expects."""
    live_env["api"]._item = {"Id": "r1", "Type": "Recording", "Name": "A Recording"}
    run_play({"id": "r1"}, resume=False)
    assert live_env["asked"][0]["enable_direct_play"] is True
    assert live_env["li"].path == LIVE_URL
    assert live_env["li"].props.get("isrealtimestream") == "true"
    assert "Live" not in _claim()


def test_a_live_play_names_the_live_stream_the_server_opened(live_env):
    api = live_env["api"]
    opened = api.playback_info

    def playback_info(item_id, profile, start_ticks=0, **kwargs):
        info = opened(item_id, profile, start_ticks, **kwargs)
        info["MediaSources"][0]["LiveStreamId"] = "ls1"
        return info

    api.playback_info = playback_info
    run_play({"id": "c1"}, resume=False)
    assert _claim()["LiveStreamId"] == "ls1"


def test_a_failed_resolve_closes_the_live_stream_it_opened(live_env):
    """No play reports it, so nothing else would give the tuner back."""
    api = live_env["api"]
    closed = []
    api.close_live_stream = lambda stream_id, timeout=None: closed.append(stream_id)
    api.playback_info = lambda *a, **k: {
        "MediaSources": [
            {"Id": "src1", "IsInfiniteStream": True, "LiveStreamId": "ls1"}
        ],
        "PlaySessionId": "ps1",
    }
    run_play({"id": "c1"}, resume=False)
    assert closed == ["ls1"]
    assert live_env["li"].path == ""  # nothing was resolved


def test_a_failure_after_playback_info_closes_the_live_stream(live_env, monkeypatch):
    """Nothing will play or report what PlaybackInfo opened."""
    api = live_env["api"]
    closed = []
    api.close_live_stream = lambda stream_id, timeout=None: closed.append(stream_id)
    opened = api.playback_info

    def playback_info(item_id, profile, start_ticks=0, **kwargs):
        info = opened(item_id, profile, start_ticks, **kwargs)
        info["MediaSources"][0]["LiveStreamId"] = "ls1"
        return info

    def broken(*args, **kwargs):
        raise RuntimeError("the ListItem could not be built")

    api.playback_info = playback_info
    monkeypatch.setattr(play.listitems, "build", broken)
    with pytest.raises(RuntimeError):
        run_play({"id": "c1"}, resume=False)
    assert closed == ["ls1"]


def test_an_item_on_demand_names_no_live_stream(resume_env):
    from kofin.core import state

    run_play({"id": "ep1"}, resume=False)
    claim = state.claim_play_item(resume_env["li"].path)
    assert claim is not None
    assert "LiveStreamId" not in claim


def test_an_item_on_demand_is_not_realtime(resume_env):
    run_play({"id": "ep1"}, resume=False)
    assert "isrealtimestream" not in resume_env["li"].props


# --- a resolve Kodi stops -----------------------------------------------------
#
# Cancelling the busy dialog stops the script, and Kodi's GUI thread waits up to
# five seconds for it and every thread it started; a resolve that carried on
# kept the GUI frozen for as long as it ran.


def _outcomes(monkeypatch):
    outcomes, toasts = [], []
    monkeypatch.setattr(
        "xbmcplugin.setResolvedUrl", lambda h, ok, li: outcomes.append(ok)
    )
    monkeypatch.setattr(play.toast, "show", lambda *a, **k: toasts.append(a))
    return outcomes, toasts


def test_the_play_route_hands_its_stop_check_to_the_transport(resume_env, stop_flag):
    run_play({"id": "ep1"}, resume=False)
    abort = resume_env["wired"]["abort"]
    assert abort() is False
    stop_flag["raised"] = True
    assert abort() is True


def test_a_request_the_stop_cut_short_resolves_nothing_and_says_nothing(
    resume_env, monkeypatch
):
    """A cancel is not an outage: no toast, and the handle answered empty."""
    from kofin.core import state
    from kofin.core.http import Abandoned

    outcomes, toasts = _outcomes(monkeypatch)

    def abandoned(*args, **kwargs):
        raise Abandoned("POST /PlaybackInfo: abandoned while stopping")

    resume_env["api"].playback_info = abandoned
    run_play({"id": "ep1"}, resume=False)
    assert outcomes == [False]
    assert toasts == []
    assert state.claim_play_item_of("ep1") is None


def test_a_stop_raised_mid_resolve_hands_nothing_on(live_env, stop_flag, monkeypatch):
    """A subtitle fetch the stop cuts short ends without an error, so the route
    looks once more before it queues or resolves anything; and the live stream
    PlaybackInfo opened is closed, since no play will report it."""
    outcomes, toasts = _outcomes(monkeypatch)
    from kofin.core.api import LEAVE_TIMEOUT

    api = live_env["api"]
    closed = []
    api.close_live_stream = lambda stream_id, timeout=None: closed.append(
        (stream_id, timeout)
    )
    opened = api.playback_info

    def playback_info(item_id, profile, start_ticks=0, **kwargs):
        info = opened(item_id, profile, start_ticks, **kwargs)
        info["MediaSources"][0]["LiveStreamId"] = "ls1"
        stop_flag["raised"] = True  # cancelled while the server answered
        return info

    api.playback_info = playback_info
    run_play({"id": "c1"}, resume=False)
    assert outcomes == [False]
    assert toasts == []
    # On the teardown budget: Kodi's GUI waits on this thread.
    assert closed == [("ls1", LEAVE_TIMEOUT)]
    assert _claim() is None


def test_a_stopped_plays_close_runs_to_a_deadline(live_env, stop_flag, monkeypatch):
    """A connect and a read budget are not a deadline: a server answering
    slowly can stretch them. The close's transport is cut once
    CLOSE_DEADLINE_SECONDS have passed, as a stopped request is."""
    clock = {"now": 100.0}
    monkeypatch.setattr(play.time, "monotonic", lambda: clock["now"])
    api = live_env["api"]
    closers = []

    def close(stream_id, timeout=None):
        closers.append(live_env["wired"]["abort"])

    api.close_live_stream = close
    opened = api.playback_info

    def playback_info(item_id, profile, start_ticks=0, **kwargs):
        info = opened(item_id, profile, start_ticks, **kwargs)
        info["MediaSources"][0]["LiveStreamId"] = "ls1"
        stop_flag["raised"] = True
        return info

    api.playback_info = playback_info
    run_play({"id": "c1"}, resume=False)
    [deadline] = closers
    assert deadline() is False  # the close may still be sent
    clock["now"] += play.CLOSE_DEADLINE_SECONDS + 0.01
    assert deadline() is True


def test_a_play_cancelled_while_it_imported_asks_nothing(
    resume_env, stop_flag, monkeypatch
):
    """The stop can come before the route starts: a cold interpreter spends
    most of a second importing on a Pi."""
    outcomes, toasts = _outcomes(monkeypatch)
    stop_flag["raised"] = True
    run_play({"id": "ep1"}, resume=False)
    assert outcomes == [False]
    assert toasts == []
    assert resume_env["wired"] == {}  # no transport, so no request


def test_the_stop_check_default_py_made_is_the_one_used(resume_env, monkeypatch):
    """default.py makes a play's check before its imports; the route must
    not make a later one that a cancel during them never reached."""
    from kofin.plugin.router import Request

    outcomes, _toasts = _outcomes(monkeypatch)
    play.play(Request("plugin://x/", 1, {"id": "ep1"}, False, stop=lambda: True))
    assert outcomes == [False]
    assert resume_env["wired"] == {}


def test_a_cancel_never_falls_back_to_the_download(downloaded_env, monkeypatch):
    """The download fallback is for a server that is not answering. A fetch
    the stop cut short ends the play rather than resolving the file."""
    from kofin.core import state
    from kofin.core.http import Abandoned

    outcomes, toasts = _outcomes(monkeypatch)
    monkeypatch.setattr(play, "catalogue_item", lambda item_id: None)
    monkeypatch.setattr(
        play, "download_item", lambda item_id: {"Id": "ep1", "Type": "Episode"}
    )

    def abandoned(item_id):
        raise Abandoned("GET /Items/ep1: abandoned while stopping")

    downloaded_env["api"].item = abandoned
    run_play({"id": "ep1"}, resume=False)
    assert outcomes == [False]
    assert toasts == []
    assert downloaded_env["li"].path == ""
    assert state.claim_play_item("/dl/ep1.mp4") is None


def test_a_stop_before_a_download_is_handed_on_resolves_nothing(
    downloaded_env, stop_flag, monkeypatch
):
    from kofin.core import state

    outcomes, toasts = _outcomes(monkeypatch)
    monkeypatch.setattr(play, "catalogue_item", lambda item_id: None)
    fetched = downloaded_env["api"].item

    def item(item_id):
        stop_flag["raised"] = True  # cancelled while the server answered
        return fetched(item_id)

    downloaded_env["api"].item = item
    run_play({"id": "ep1"}, resume=False)
    assert outcomes == [False]
    assert toasts == []
    assert downloaded_env["li"].path == ""
    assert state.claim_play_item("/dl/ep1.mp4") is None


# -- multi-part items -----------------------------------------------------------


class PartsApi(ResumeApi):
    """A two-file movie: the server lists the second file as an item."""

    def __init__(self, item, parts=None, fail=False):
        super().__init__(item)
        self.parts = parts if parts is not None else [{"Id": "p2", "Name": "Part 2"}]
        self.fail = fail
        self.asked = []

    def additional_parts(self, item_id):
        self.asked.append(item_id)
        if self.fail:
            raise play.JellyfinError("boom")
        return {"Items": self.parts}


class QueueEntry:
    def __init__(self, path):
        self.path = path

    def getPath(self):
        return self.path


class VideoQueue:
    """Kodi's video playlist, playing ``entries[position]``."""

    def __init__(self, entries, position):
        self.entries = [QueueEntry(path) for path in entries]
        self.position = position
        self.added = []

    def __call__(self, kind):
        assert kind == play.xbmc.PLAYLIST_VIDEO
        return self

    def getposition(self):
        return self.position

    def size(self):
        return len(self.entries)

    def __getitem__(self, index):
        return self.entries[index]

    def add(self, url, li=None, index=-1):
        self.added.append((url, index))
        self.entries.insert(index, QueueEntry(url))


MOVIE_URL = "plugin://plugin.video.kofin/?mode=play&id=m1"


@pytest.fixture
def parts_env(resume_env, monkeypatch):
    movie = {
        "Id": "m1",
        "Type": "Movie",
        "Name": "A Movie",
        "PartCount": 2,
        "RunTimeTicks": 1500 * 10_000_000,
        "UserData": {},
    }
    api = PartsApi(movie)
    api.http = None

    class ApiFactory:
        @staticmethod
        def for_plugin(creds, abort=None):
            return api

    monkeypatch.setattr(play, "Api", ApiFactory)
    resume_env["api"] = api
    queue = VideoQueue([MOVIE_URL], 0)
    monkeypatch.setattr(play.xbmc, "PlayList", queue)
    resume_env["queue"] = queue
    return resume_env


def claim_of(env):
    return play.state.claim_play_item(env["li"].path)


def test_a_multi_part_movie_queues_its_parts_behind_the_entry_kodi_resolves(
    parts_env,
):
    run_play({"id": "m1", "transcode": "1", "bitrate": "8", "audioindex": "3"}, True)

    queue = parts_env["queue"]
    assert len(queue.added) == 1
    url, index = queue.added[0]
    assert index == 1
    query = dict(parse_qsl(url.split("?", 1)[1]))
    # Served as the play asked, asked nothing, and on the part's own tracks.
    assert query == {
        "mode": "play",
        "id": "p2",
        "unattended": "1",
        "transcode": "1",
        "bitrate": "8",
    }
    claim = claim_of(parts_env)
    assert claim["Parts"] == [{"Id": "p2", "Url": url}]
    assert claim["PartsQueued"] is True


def test_a_play_outside_the_playlist_leaves_the_parts_to_the_service(parts_env):
    parts_env["queue"].position = -1

    run_play({"id": "m1"}, True)

    assert parts_env["queue"].added == []
    claim = claim_of(parts_env)
    assert [part["Id"] for part in claim["Parts"]] == ["p2"]
    assert claim["PartsQueued"] is False


def test_a_restart_does_not_queue_the_parts_twice(parts_env):
    queue = parts_env["queue"]
    queue.entries.append(QueueEntry(play.part_url("p2", play_request({}))))

    run_play({"id": "m1", "audioindex": "2", "startticks": "100"}, False)

    assert queue.added == []
    assert claim_of(parts_env)["PartsQueued"] is True


def test_an_unattended_play_queues_what_its_sender_named(parts_env):
    run_play({"id": "m1", "unattended": "1"}, False)

    assert parts_env["api"].asked == []
    assert "Parts" not in claim_of(parts_env)


def test_parts_the_server_will_not_list_cost_the_parts_not_the_play(parts_env):
    parts_env["api"].fail = True

    run_play({"id": "m1"}, False)

    assert parts_env["resolved"]
    assert "Parts" not in claim_of(parts_env)


def test_the_parts_are_those_of_the_version_that_plays(parts_env):
    run_play({"id": "m1", "mediasourceid": "v2"}, False)

    assert parts_env["api"].asked == ["v2"]


def test_a_single_file_asks_for_no_parts(parts_env):
    parts_env["api"]._item["PartCount"] = None

    run_play({"id": "m1"}, False)

    assert parts_env["api"].asked == []
    assert parts_env["queue"].added == []


def play_request(params):
    from kofin.plugin.router import Request

    return Request("plugin://x/", 1, params, False)
