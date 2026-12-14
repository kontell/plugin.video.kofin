"""Playback resolve: PlaybackInfo -> stream URL -> setResolvedUrl.

No interactive dialogs in this path — the device profile decides everything.
The resolved play's state is queued on kofin.play.json for the service-side
player to claim and report.
"""

import os
import threading
from typing import Any, Dict, List, Optional, Tuple, cast
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import xbmc
import xbmcgui
import xbmcplugin

from kofin import buildconfig
from kofin.core import deviceprofile, kodirpc, settings, state, streams, toast
from kofin.core.api import Api
from kofin.core.http import JellyfinError
from kofin.core.log import Logger
from kofin.core.settings import Credentials
from kofin.core.urls import (
    BASE_URL,
    PARAM_AUDIO_INDEX,
    PARAM_BITRATE,
    PARAM_BURN_SUBS,
    PARAM_MEDIA_SOURCE,
    PARAM_SUBTITLE_INDEX,
    PARAM_TRANSCODE,
    STREAM_REQUEST_PARAMS,
    plugin_url,
)
from kofin.plugin import listitems, subtitles
from kofin.plugin.router import Request

LOG = Logger(__name__)

JsonDict = Dict[str, Any]

# The types Jellyfin stacks the files of (``-cd1``, ``-disc2``, ``-part3``).
PART_TYPES = frozenset({"Movie", "Episode"})

MIME_BY_CONTAINER = {
    "mp4": "video/mp4",
    "m4v": "video/mp4",
    "mkv": "video/x-matroska",
    "webm": "video/webm",
    "avi": "video/avi",
    "ts": "video/mp2t",
    "mpegts": "video/mp2t",
    "mov": "video/quicktime",
    "flac": "audio/flac",
    "mp3": "audio/mpeg",
    "aac": "audio/aac",
    "m4a": "audio/mp4",
    "ogg": "audio/ogg",
    "opus": "audio/ogg",
    "wav": "audio/wav",
}
HLS_MIME = "application/x-mpegURL"

AUDIO_TYPES = frozenset({"Audio"})

TEMPO_ADDON = "inputstream.tempo"
# Play methods the fine-sync add-on can take: a file, the server's static
# stream, or a transcode.
#
# A transcode is HLS off a playlist the server is still writing. It is included
# because it is the case that needs fine sync *most*: a transcoded member cannot
# be seeked accurately (Kodi snaps to a segment boundary), so before this the
# only way to align one was to restart the stream at the target — several
# seconds of black. A rate pulse touches the transport not at all, so it is the
# one correction a transcode can actually take.
TEMPO_METHODS = frozenset({"DirectPlay", "DirectStream", "Transcode"})

# Fine sync shortens Kodi 22's player queue to 1s so a pulse is audible in ~2s.
# A segmented stream cannot live on that: the server's HLS segments are 3s by
# default, and a queue shorter than a segment cannot bridge a boundary, so the
# player drains and re-caches at every one — measured as a stall every ~3s, a
# visible stutter, and a stream that sampled between 0.75x and 1.49x. The queue
# is read when the player object is constructed, so it can be sized for the
# route about to play rather than once for the session.
QUEUE_SETTING = "videoplayer.queuetimesize"  # tenths of a second
TRANSCODE_MIN_QUEUE_TENTHS = 40  # 4.0s, clear of the usual 3s segment


def _size_player_queue(session: JsonDict, play_method: str) -> Optional[float]:
    """Set the player queue for the route about to play; its size in seconds.

    None when there is nothing to size (Kodi 21 has no such setting and is
    fixed at 8s, and a session that never shortened publishes no sizes).
    """
    short = session.get("queue_short_tenths")
    full = session.get("queue_full_tenths")

    if not short:
        return None

    try:
        if play_method == "Transcode":
            tenths = max(int(full or 0), TRANSCODE_MIN_QUEUE_TENTHS)
        else:
            tenths = int(short)
    except (TypeError, ValueError):
        return None

    if not kodirpc.set_kodi_setting(QUEUE_SETTING, tenths):
        return None

    return tenths / 10.0


def tempo_route(
    item: JsonDict,
    play_method: str,
    source: Optional[JsonDict] = None,
    live: bool = False,
) -> Optional[JsonDict]:
    """The inputstream.tempo route for this play, or None.

    While the service is in a SyncPlay group with fine sync armed
    (``state.syncplay_tempo``), every video item goes through inputstream.tempo
    so the scheduler can nudge it; the claim carries the same route so the
    service knows the playback is nudgeable. Audio never does: PAPlayer has its
    own choreography and the group converges it on commands. Nor does a disc
    image played whole: the add-on reads it through ffmpeg as one file, not as
    a disc, so the group converges it on commands as well.

    The player queue is sized here too, for the route rather than the session:
    the shortened one for a direct route, and at least the segment duration for
    a transcode, which cannot bridge a segment boundary on a 1s queue.

    A transcode carries its manifest type as well. The add-on is
    ffmpegdirect-based and takes ``manifest_type`` for a playlist stream; without
    it the ffmpeg open path has to guess at a URL that has no container
    extension, and the server's HLS playlist is still being written.

    A live stream is routed in the add-on's **timeshift** mode: as a plain
    stream a live URL behaves exactly as under inputstream.ffmpeg — no buffer,
    no pause, no skip — and timeshift is the class whose disk buffer gives a
    live channel those and lets a member fall behind its edge to meet the
    group (the add-on applies the rate where Kodi reads from that buffer).
    """
    if item.get("Type") in AUDIO_TYPES or play_method not in TEMPO_METHODS:
        return None
    if source is not None and play_method != "Transcode" and is_disc_image(source):
        return None
    session = state.syncplay_tempo()
    path = session.get("file")
    if not path:
        return None
    sized = _size_player_queue(session, play_method)
    if sized is None:
        try:
            queue_secs = float(session.get("queue_secs") or 8.0)
        except (TypeError, ValueError):
            queue_secs = 8.0
    else:
        queue_secs = sized
    route = {"File": str(path), "QueueSecs": queue_secs}
    if play_method == "Transcode":
        sub = ((source or {}).get("TranscodingSubProtocol") or "hls").lower()
        route["ManifestType"] = sub if sub in ("hls", "dash") else ""
    elif ((source or {}).get("Container") or "").lower() in ("hls", "m3u8"):
        # A provider's own live playlist, played direct (stream_url).
        route["ManifestType"] = "hls"
    if live:
        route["StreamMode"] = "timeshift"
    return route


def stamp_tempo_route(li: xbmcgui.ListItem, route: JsonDict) -> None:
    """The inputstream.tempo property contract (its CLAUDE.md): the add-on
    starts at 1.0x, polls the tempo file for live changes, and reports time
    ``queue_secs`` behind the demux head. ``start_time`` is deliberately not
    set — it arms a hold meant for PAPlayer resumes, and VideoPlayer seeks the
    demuxer before any output starts."""
    li.setProperty("inputstream", TEMPO_ADDON)
    li.setProperty("%s.tempo" % TEMPO_ADDON, "1.0")
    li.setProperty("%s.tempo_file" % TEMPO_ADDON, route["File"])
    li.setProperty("%s.queue_secs" % TEMPO_ADDON, "%g" % route["QueueSecs"])
    if route.get("ManifestType"):
        # A playlist stream: tell the ffmpeg open path what it is rather than
        # leaving it to infer from a URL with no container extension.
        li.setProperty("%s.manifest_type" % TEMPO_ADDON, route["ManifestType"])
    if route.get("StreamMode"):
        # Live: the add-on's timeshift class, which is what pvr.iptvsimple and
        # pvr.kofin stamp for a live channel through ffmpegdirect.
        li.setProperty("%s.is_realtime_stream" % TEMPO_ADDON, "true")
        li.setProperty("%s.stream_mode" % TEMPO_ADDON, route["StreamMode"])


def pick_media_source(
    sources: List[JsonDict], mediasource_id: Optional[str] = None
) -> JsonDict:
    """Select a MediaSource for playback.

    Library version rows pass ``mediasourceid`` so the alternate file is used;
    primary movie URLs omit it and take the first source. A missing id falls
    back to the first source (server may have reorganized sources).
    """
    if not sources:
        raise JellyfinError("no media sources")
    wanted = (mediasource_id or "").strip()
    if wanted:
        for source in sources:
            if source.get("Id") == wanted:
                return source
        LOG.warning("mediasourceid %s not in PlaybackInfo; using first source", wanted)
    return sources[0]


def is_disc_image(source: JsonDict) -> bool:
    """Whether the source is a disc image (an ISO), which Kodi plays as a disc."""
    return source.get("VideoType") == "Iso"


def stream_url(
    server: str,
    item: JsonDict,
    source: JsonDict,
    device_id: str,
    play_session_id: str,
    server_stream: bool = False,
) -> Tuple[str, str]:
    """(url, play method) for a MediaSource; raises on unplayable.

    Every stream served off the transcoding endpoint reports as Transcode,
    remux included — the same call pvr.kofin and jellyfin-kodi make. The
    dashboard's remux-vs-transcode wording comes from the server's own
    TranscodingInfo (IsVideoDirect/IsAudioDirect), not from this value, so
    reporting a stream copy as DirectStream here buys nothing and costs the
    session-close and drift-correction paths their signal.

    ``server_stream`` is a play that asked for a stream the server makes (the
    transcode context item, Force transcode or Force remux); only a disc image
    reads it, since every other source follows PlaybackInfo's answer.
    """
    # A live channel never takes the static branch, whatever the source
    # claims to support: /stream?static=true of an infinite stream hands
    # Kodi's demuxer a download that never begins (measured, P0b of the pvr
    # sync plan — "OpenDemuxStream - Error creating demuxer" after ~30 s).
    # When the server allows direct play the source's Path is the provider's
    # own stream, played straight from the provider as pvr.kofin does — the
    # one live stream whose clock every member shares (P4: the server's
    # transcode jobs restamp each session from zero). Otherwise the
    # session's live.m3u8 (AutoOpenLiveStream is already in every
    # PlaybackInfo this module makes) is the stream that plays.
    live = bool(source.get("IsInfiniteStream")) or item.get("Type") == "TvChannel"
    path = source.get("Path") or ""
    if (
        live
        and source.get("SupportsDirectPlay")
        and not source.get("TranscodingUrl")
        and path.startswith(("http://", "https://"))
    ):
        return path, "DirectPlay"
    # A disc image is handed over whole as `.iso`, whatever PlaybackInfo
    # answers: Kodi opens a URL with that extension through its disc player
    # (menus, titles, the Blu-ray layers), and the server serves an image
    # statically under any extension. Named after its probed container, Kodi
    # demuxes the raw image as one file; and an image the server could not
    # probe has no video codec, matches no direct-play profile, and is
    # answered with a transcode its ffmpeg cannot open.
    if not live and not server_stream and is_disc_image(source):
        return _static_url(server, item, source, ".iso", device_id, play_session_id)
    if not live and (
        source.get("SupportsDirectPlay") or source.get("SupportsDirectStream")
    ):
        container = (source.get("Container") or "").split(",")[0]
        suffix = ".%s" % container if container else ""
        return _static_url(server, item, source, suffix, device_id, play_session_id)
    transcoding_url = source.get("TranscodingUrl")
    if transcoding_url:
        return server + transcoding_url, "Transcode"
    raise JellyfinError(
        "no playable stream for %s (%s)" % (item.get("Id"), source.get("Id"))
    )


def _static_url(
    server: str,
    item: JsonDict,
    source: JsonDict,
    suffix: str,
    device_id: str,
    play_session_id: str,
) -> Tuple[str, str]:
    kind = "Audio" if item.get("Type") in AUDIO_TYPES else "Videos"
    url = (
        "%s/%s/%s/stream%s?static=true&mediaSourceId=%s&deviceId=%s&playSessionId=%s"
        % (
            server,
            kind,
            item.get("Id", ""),
            suffix,
            source.get("Id", ""),
            device_id,
            play_session_id,
        )
    )
    return url, "DirectStream"


def mime_for(source: JsonDict, play_method: str) -> str:
    """The MIME type to hand Kodi for the resolved stream.

    A transcode is only HLS when the server says so. The music transcoding
    profile is plain http (``TranscodingSubProtocol: "http"``), and labelling
    that stream as an HLS playlist makes Kodi try to parse the audio as m3u8;
    it gets the transcoded container's type instead. A disc image has none:
    its probed container is the stream inside the disc, not the image.
    """
    if play_method == "Transcode":
        if (source.get("TranscodingSubProtocol") or "hls").lower() == "hls":
            return HLS_MIME
        container = source.get("TranscodingContainer") or ""
    elif is_disc_image(source):
        return ""
    else:
        container = (source.get("Container") or "").split(",")[0]
    return MIME_BY_CONTAINER.get(container.lower(), "")


def rewrite_bitrates(url: str, budget_bps: int, audio_cap_kbps: int) -> str:
    """Replace the server's bitrates with our split of ``budget_bps``.

    Params are spliced textually rather than re-encoded, as pvr.kofin does:
    the transcoding URL carries opaque values (PlaySessionId, api_key) that a
    parse/re-encode round trip has no business touching.
    """
    base, _, query = url.partition("?")
    if not query:
        return url
    kept = [
        param
        for param in query.split("&")
        if not param.startswith(("VideoBitrate=", "AudioBitrate="))
    ]
    audio = deviceprofile.audio_bitrate_bps(audio_cap_kbps, budget_bps)
    kept.append("VideoBitrate=%d" % max(budget_bps - audio, 0))
    kept.append("AudioBitrate=%d" % audio)
    return "%s?%s" % (base, "&".join(kept))


def deny_video_stream_copy(url: str) -> str:
    """Take the video stream copy off the table for a forced transcode.

    No bitrate can do this. Jellyfin allows the copy whenever the requested
    VideoBitrate is at or above the source's, so a budget high enough to be
    worth asking for is a budget that permits a copy -- and any budget low
    enough to forbid one is a quality choice the user did not make. Measured
    before this call existed, on an HEVC 2,000,962 + AAC 224,000 source sized
    to its own 2,231,688 total: kofin asked for 2,008,520 video, the server
    answered ``-codec:v:0 copy`` and re-encoded the audio instead, which had
    missed its share by 832 bits. Which stream got re-encoded turned on the
    source's audio share rather than on anything the user asked for.

    So the intent is stated instead of implied: ``allowVideoStreamCopy=false``
    makes ``CanStreamCopyVideo`` answer no whatever the bitrates say.
    """
    return _deny_stream_copy(url, "allowVideoStreamCopy")


def deny_audio_stream_copy(url: str) -> str:
    """Take the audio stream copy off the table for a forced transcode.

    Same pin as video: if E-AC3 is on the TranscodingProfile and the URL then
    asks for an AudioBitrate below the source, StreamBuilder has already
    collapsed AudioCodec to eac3 and 10.11 cannot encode it. Force transcode
    names the preferred encode target on the profile *and* denies the copy
    here. Music PlaybackInfo never reaches this — see the play path.
    """
    return _deny_stream_copy(url, "allowAudioStreamCopy")


def _deny_stream_copy(url: str, flag: str) -> str:
    base, _, query = url.partition("?")
    if not query:
        return url
    prefix = flag + "="
    kept = [param for param in query.split("&") if not param.startswith(prefix)]
    kept.append(flag + "=false")
    return "%s?%s" % (base, "&".join(kept))


def play_state(
    item: JsonDict,
    source: JsonDict,
    url: str,
    play_method: str,
    play_session_id: str,
    device_id: str,
    start_seconds: float,
    attached: Optional[List[int]] = None,
    deferred: Optional[List[streams.Attachment]] = None,
    fetchable: Optional[List[streams.Attachment]] = None,
    request_params: Optional[Dict[str, str]] = None,
    streams_menu: bool = True,
) -> JsonDict:
    """The play state the service claims: what the resolved playback is,
    how it is served, and (unless ``streams_menu`` is off — a downloaded
    play, whose one file has only the tracks it was made with) everything
    the stream menu needs, resolved while the PlaybackInfo is fresh."""
    play_item = {
        "Id": item.get("Id", ""),
        "Type": item.get("Type", ""),
        # Carried so the service can name the item in a dialog after playback
        # ends, without a round trip for something it already had.
        "Name": item.get("Name", ""),
        # Same reason, and it has to travel: the dialog in question is the
        # delete offer, and the queue entry is all the service gets. The
        # server answers this per account on the fetch above, with no Fields
        # request needed (verified on 10.11).
        "CanDelete": bool(item.get("CanDelete")),
        "SeriesId": item.get("SeriesId", ""),
        "Path": url,
        "PlayMethod": play_method,
        "PlaySessionId": play_session_id,
        "MediaSourceId": source.get("Id", ""),
        "DeviceId": device_id,
        "Runtime": int(source.get("RunTimeTicks") or item.get("RunTimeTicks") or 0),
        "AudioStreamIndex": source.get("DefaultAudioStreamIndex"),
        "SubtitleStreamIndex": source.get("DefaultSubtitleStreamIndex"),
        "CurrentPosition": start_seconds,
    }
    if streams_menu:
        # Everything the stream menu needs, resolved here because the
        # PlaybackInfo that answers it has just been made — the menu costs no
        # round trip and is complete before the first frame. The service
        # moves this to a window property when it claims the playback, since
        # by then the queue entry is gone and the context item runs in a
        # third process.
        play_item["Streams"] = {
            "MediaStreams": streams.summarize(source),
            # The setSubtitles order, which is what makes a Jellyfin index
            # translatable to a Kodi subtitle number at all.
            "Attached": list(attached or []),
            # Every embedded text track the server can hand over as a file,
            # whether or not this play asked for one. Whole attachments rather
            # than indices, because the service fetches them by URL and names
            # the files exactly as the play path would have
            # (plugin/subtitles.py) — this is what lets a subtitle picked from
            # the menu arrive without resolving a new stream.
            "Fetchable": [item._asdict() for item in fetchable or []],
            # Of those, the one this play resolved with and did not get inside
            # its budget: chased automatically as soon as the service claims.
            "Deferred": [item.stream_index for item in deferred or []],
            # A restart has to reproduce *this* play method, and a context
            # transcode's bitrate lives nowhere else — the settings would
            # resolve it back to direct play.
            "Request": dict(request_params or {}),
        }
    return play_item


def additional_parts(api: Api, item: JsonDict, source_id: str) -> List[JsonDict]:
    """The parts after the first of a multi-part movie or episode, in play
    order: one item each on the server, played and reported as such, as
    Jellyfin's own clients do. Those of the version that plays. A failed
    listing costs the parts, not the play."""
    if item.get("Type") not in PART_TYPES:
        return []
    try:
        count = int(item.get("PartCount") or 0)
    except (TypeError, ValueError):
        count = 0
    if count < 2:
        return []
    try:
        listing = api.additional_parts(source_id or item.get("Id", ""))
    except JellyfinError as error:
        LOG.warning("parts of %s not listed: %s", item.get("Id"), error)
        return []
    return [
        part
        for part in listing.get("Items") or []
        if isinstance(part, dict) and part.get("Id")
    ]


def part_url(part_id: str, request: Request) -> str:
    """A queued part's play URL, served as the play that queued it asked (a
    transcode, its bitrate, a burned subtitle). Track indices stay behind:
    they are the first file's."""
    params = {"mode": "play", "id": part_id}
    for key in (PARAM_TRANSCODE, PARAM_BITRATE, PARAM_BURN_SUBS):
        value = request.params.get(key)
        if value:
            params[key] = value
    return plugin_url(params)


def _entry_id(playlist: xbmc.PlayList, position: int) -> str:
    """The item a kofin URL at ``position`` of the playlist plays, or ''."""
    if not 0 <= position < playlist.size():
        return ""
    # Kodi's PlayList is indexable; its stub is not.
    path = str(cast(Any, playlist)[position].getPath())
    if not path.startswith(BASE_URL):
        return ""
    return str((parse_qs(urlsplit(path).query).get("id") or [""])[0])


def queue_parts(
    request: Request, item_id: str, parts: List[JsonDict], server: str
) -> bool:
    """Queue the parts behind the entry Kodi is resolving, where Kodi plays
    them next as it plays any queue. True when they are queued: Kodi is
    resolving the current entry of its video playlist, which it does for a
    play from a library window, a library widget or a kofin listing. A play
    outside the playlist (a widget's plugin row, a RunPlugin play) is left to
    the service, which starts the parts when the first ends.

    Parts already behind the entry are this play's, restarted (the stream
    menu), or queued by the remote control that sent it, and are not queued
    twice. A play that names where it starts (a SyncPlay group start) plays
    what its group queues."""
    playlist = xbmc.PlayList(xbmc.PLAYLIST_VIDEO)
    position = playlist.getposition()
    if _entry_id(playlist, position) != item_id:
        return False
    if _entry_id(playlist, position + 1) == parts[0]["Id"]:
        return True
    if request.params.get("startticks"):
        return False
    for offset, part in enumerate(parts):
        url = part_url(str(part["Id"]), request)
        li = listitems.build(part, server, resume_seconds=0)
        li.setProperty("IsPlayable", "true")
        playlist.add(url, li, position + 1 + offset)
    return True


def prefetch_segments(api: Api, item: JsonDict) -> Optional[List[JsonDict]]:
    """Warm the media-segments fetch on the play path (plan §2d): the parsed
    segments ride the play-state queue so the service-side checker is armed
    before the first frame, killing the t≈0 Intro race. None on failure —
    the service then falls back to its own bounded-retry fetch."""
    if item.get("Type") not in ("Movie", "Episode"):
        return []
    if not settings.get_bool("mediaSegmentsEnabled"):
        return []
    from kofin.core.segments import parse_segments

    try:
        return parse_segments(api.media_segments(item.get("Id", "")))
    except Exception as error:
        LOG.debug("segments prefetch failed for %s: %s", item.get("Id"), error)
        return None


def resume_start_ticks(item: JsonDict, dbid: str) -> int:
    """Where a resume actually starts, in ticks.

    For a library row that is the bookmark in Kodi's own database, taken
    verbatim. Kodi seeks a library item to that bookmark and ignores what the
    resolved item says — measured: with the bookmark at 200s and the resolved
    item stating 895s, playback landed at 200s — so any other answer is a
    number nothing acts on. It is also the time Kodi's resume prompt just
    quoted at the user, and the sync writes it from the server's position with
    the resume offset already applied, so applying the offset again here would
    double it.

    Everything else — a plugin listing, a row kofin cannot read — has no Kodi
    bookmark to seek to. There the resolved item's resume point is the only one
    in play, so the server's position (offset applied here) is both the answer
    and what Kodi will act on.

    A readable row whose bookmark is 0 answers 0: Kodi will start at the
    beginning whatever the server thinks, and saying so is the honest report.
    """
    media = listitems.MEDIATYPE.get(item.get("Type", ""), "")
    if dbid.isdigit() and media in kodirpc.RESUME_QUERY:
        kodi_resume = kodirpc.resume_seconds(int(dbid), media)
        if kodi_resume is not None:
            return int(kodi_resume * 10_000_000)
    position = float((item.get("UserData") or {}).get("PlaybackPositionTicks") or 0)
    return int(settings.adjusted_resume(position / 10_000_000) * 10_000_000)


def _stream_index(raw: Optional[str]) -> Optional[int]:
    """A stream-index play param, or None when absent or junk.

    ``-1`` is meaningful and passes through: it is how Jellyfin is told "no
    subtitle", as distinct from omitting the parameter and letting the user's
    profile choose one.
    """
    if raw is None or raw == "":
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def downloaded_file(item_id: str) -> Optional[str]:
    """The absolute path of this item's completed download, or None.

    None covers every reason there is nothing to play locally, and they are
    not distinguished because none of them changes the answer: no row at
    all, a download still running or failed, a row that never recorded a
    target, and a row whose file has since gone from under it.
    """
    if not buildconfig.legacy_features():
        return None
    from kofin.downloads import downloads_root, files, store

    row = store.get(item_id)
    if row is None or row.state != store.DONE or not row.rel_path:
        return None

    path = files.absolute_path(downloads_root(), row.rel_path)
    return path if os.path.exists(path) else None


def stream_requested(request: Request) -> bool:
    """Whether this request names a stream or quality the server must serve.

    A download is one file with the tracks it was made with, so a request
    that asks for a particular media source, audio or subtitle track, or a
    transcode at a stated bitrate is asking for something only the server
    can answer — it streams even when a download exists. This is also what
    keeps the stream menu's restart (plugin/streams.py) resolving back to
    the server it was picked from. The names live in core/urls.py beside
    the builder (P2.2).
    """
    return any(request.params.get(name) for name in STREAM_REQUEST_PARAMS)


def _resolve_to(request: Request, listitem: xbmcgui.ListItem, path: str) -> None:
    """Hand the resolved item back — to the directory handle that asked, or,
    when there is none (a RunPlugin play, a SyncPlay group start), to the
    player directly. The one tail every resolve ends in (P2.2)."""
    if request.handle >= 0:
        xbmcplugin.setResolvedUrl(request.handle, True, listitem)
    else:
        xbmc.Player().play(path, listitem)


def offline_answer(request: Request, item_id: str) -> bool:
    """Handle the play entirely locally when the server is unreachable.

    A downloaded item reached through a *library* row never arrives here —
    its row points at the file (V4) — but one reached from a kofin listing
    (Continue watching, a widget) or from a SyncPlay group start does, and
    refusing to play a file sitting on disk would be absurd. Anything not
    downloaded is answered at once instead of after the transport's budget:
    measured offline, the resolve spent ~8 s before a generic failure
    (feasibility V8).

    Online the same preference is applied further down, once the item DTO is
    in hand to claim the playback with — see :func:`resolve_downloaded`.

    True means the request is finished.
    """
    if not state.is_offline():
        return False

    path = downloaded_file(item_id)
    if path:
        LOG.info("offline: resolving %s to its download", item_id)
        listitem = xbmcgui.ListItem(path=path)
        listitem.setContentLookup(False)
        dbid = request.params.get("dbid", "")
        if dbid.isdigit():
            listitem.getVideoInfoTag().setDbId(int(dbid))
            from_start = request.params.get("fromstart") == "1"
            if request.resume and not from_start:
                # Offline the server has no position. Stamp Kodi's bookmark
                # only when the user asked to resume and the point is
                # actually resumable — a resolved item must never carry a
                # zero point (listitems.build).
                from kofin.downloads import store

                row = store.get(item_id)
                media = getattr(row, "media_type", "") if row is not None else ""
                if media in kodirpc.RESUME_QUERY:
                    point = kodirpc.resume_point(int(dbid), media)
                    if point is not None and point[0] > 0 and point[1] > 0:
                        listitem.getVideoInfoTag().setResumePoint(point[0], point[1])
        _resolve_to(request, listitem, path)
        return True

    LOG.info("offline: %s is not downloaded", item_id)
    _fail(request, 30720)
    return True


def _joined_segments(
    thread: Optional[threading.Thread],
    box: List[Optional[List[JsonDict]]],
) -> Optional[List[JsonDict]]:
    """The prefetched media segments, waiting only as long as they are worth.

    Bounded: the interactive Api budget caps the fetch, so a hung join here
    can only mean the bound itself failed — fall back rather than wait. None
    means the service falls back to its own bounded-retry fetch.
    """
    if thread is not None:
        thread.join(timeout=15.0)
    return box[0] if box else None


def resolve_downloaded(
    request: Request,
    item: JsonDict,
    path: str,
    server: str,
    device_id: str,
    start_ticks: int,
    dbid: str,
    segments: Optional[List[JsonDict]],
) -> None:
    """Resolve a play to the item's own download while the server is up.

    A downloaded item's *library* row points at the file, so playing one from
    the library never reaches this route. Everything that plays by **id**
    does — a kofin listing, a widget, and above all a SyncPlay group start,
    which by construction has no library row to go through — and every one of
    them used to resolve a server stream with the file already on disk. That
    is what left a SyncPlay follower streaming media the initiator was
    playing locally: the initiator adopts the queue for the playback it is
    already running (syncplay/manager.py), so only the follower reloads, and
    the reload came back here.

    The claim is pushed here rather than left to the service's back-fill.
    ``backfill_library_claim`` needs a Kodi database id off the
    ``Player.OnPlay`` announcement, and a group start carries none, so the
    playback would run unclaimed — no session, no reporting, no segment
    engine, no watched-to-end offer.

    No stream menu travels with it. The download is one file whose tracks are
    its own (a transcode has exactly the ones it was made with), so the
    server's MediaStreams would describe something else; a downloaded play
    from the library has no stream menu either, and this matches it.
    """
    li = listitems.build(item, server, resume_seconds=start_ticks / 10_000_000)
    if dbid.isdigit() and item.get("Type") in ("Movie", "Episode", "MusicVideo"):
        li.getVideoInfoTag().setDbId(int(dbid))
    elif dbid.isdigit() and item.get("Type") in AUDIO_TYPES:
        li.getMusicInfoTag().setDbId(int(dbid), "song")
    li.setPath(path)
    li.setContentLookup(False)
    route = tempo_route(item, "DirectPlay")
    if route:
        stamp_tempo_route(li, route)

    LOG.info("play %s via Download%s", item.get("Id", ""), " (tempo)" if route else "")
    sources = item.get("MediaSources") or [{}]
    # The same claim shape the streamed play pushes, with the downloaded
    # play's deviations stated rather than restated key by key (P2.2): the
    # file is on disk and Kodi opens it directly, which is what DirectPlay
    # means — the same method ``_offline_claim`` reports for the same file;
    # the "source" is the id alone, so the runtime is the item's and no
    # server-side default track index rides along (a download has the
    # tracks it was made with); and no stream menu travels with it.
    play_item = play_state(
        item,
        {"Id": sources[0].get("Id") or item.get("Id", "")},
        path,
        "DirectPlay",
        uuid4().hex,
        device_id,
        start_ticks / 10_000_000,
        streams_menu=False,
    )
    if route:
        play_item["Tempo"] = route
    if segments is not None:
        play_item["Segments"] = segments
    state.push_play_item(play_item)

    _resolve_to(request, li, path)


def play(request: Request) -> None:
    item_id = request.params.get("id", "")
    creds = Credentials.load()
    if not creds.is_logged_in or not item_id:
        _fail(request)
        return

    # Before any transport is built: offline, everything below is a wait
    # with a known answer.
    if offline_answer(request, item_id):
        return

    transcode = request.params.get(PARAM_TRANSCODE) == "1"
    try:
        bitrate_mbps = float(request.params.get(PARAM_BITRATE, "0"))
    except ValueError:
        bitrate_mbps = 0.0

    api = Api.for_plugin(creds)
    http = api.http
    # The media-segments prefetch shares nothing with PlaybackInfo or the
    # subtitle fetches, so it runs beside them instead of after them and its
    # round trip leaves the resolve's critical path (perf plan W2.6). The
    # item fetch stays ahead of PlaybackInfo on the main thread: StartTimeTicks
    # needs the resume position, which in the server-resume case only the item
    # DTO knows. prefetch_segments catches its own failures (None), so the
    # join can only yield segments or the service-side fallback. Daemon and
    # bounded (interactive Api budget), so an abandoned fail path leaks
    # nothing but a finishing request.
    segments_box: List[Optional[List[JsonDict]]] = []
    segments_thread: Optional[threading.Thread] = None
    try:
        item = api.item(item_id)
        segments_thread = threading.Thread(
            target=lambda: segments_box.append(prefetch_segments(api, item)),
            name="kofin-segments-prefetch",
            daemon=True,
        )
        segments_thread.start()
        from_start = request.params.get("fromstart") == "1"
        dbid = request.params.get("dbid", "")
        start_ticks = 0
        if request.resume and not from_start:
            start_ticks = resume_start_ticks(item, dbid)
        # An explicit start position wins over resume/fromstart: SyncPlay
        # group starts say exactly where the group timeline is (plan §2).
        try:
            start_ticks = int(request.params.get("startticks") or start_ticks)
        except ValueError:
            pass
        if item.get("Type") == "TvChannel":
            # Live has no position to start at: the opened live stream
            # begins at its edge, and a group position on a live item is on
            # the source clock (P4) or a member's session time (P2) — a
            # stream offset it never is.
            start_ticks = 0

        # A download the user already has beats the network, exactly as the
        # repointed library row does for the same item. Here rather than
        # beside the offline check because the claim needs the item DTO, and
        # after the start position because the resolved item carries it.
        local_path = None if stream_requested(request) else downloaded_file(item_id)
        if local_path:
            resolve_downloaded(
                request,
                item,
                local_path,
                api.server,
                creds.device_id,
                start_ticks,
                dbid,
                _joined_segments(segments_thread, segments_box),
            )
            return

        parts = additional_parts(
            api, item, request.params.get(PARAM_MEDIA_SOURCE) or item_id
        )
        config = deviceprofile.ProfileConfig.from_settings()
        profile = deviceprofile.build(
            config,
            bitrate_override_mbps=bitrate_mbps,
            force_transcode=transcode,
            burn_subtitles=request.params.get(PARAM_BURN_SUBS) == "1",
        )
        # The stream indices only bind when MediaSourceId travels with them:
        # measured, a PlaybackInfo carrying AudioStreamIndex=3 and no source id
        # came back with the server's own default and no complaint. The first
        # call cannot name a source it has not seen yet, so a request that
        # selects streams states which source it is selecting them on.
        wanted_source = request.params.get(PARAM_MEDIA_SOURCE) or ""
        audio_index = _stream_index(request.params.get(PARAM_AUDIO_INDEX))
        subtitle_index = _stream_index(request.params.get(PARAM_SUBTITLE_INDEX))
        info = api.playback_info(
            item_id,
            profile,
            start_ticks=start_ticks,
            audio_index=audio_index,
            subtitle_index=subtitle_index,
            media_source_id=wanted_source or None,
        )
        sources = info.get("MediaSources") or []
        if not sources:
            raise JellyfinError("no media sources for %s" % item_id)
        source = pick_media_source(sources, wanted_source)
        play_session_id = info.get("PlaySessionId", "")
        url, method = stream_url(
            api.server,
            item,
            source,
            creds.device_id,
            play_session_id,
            server_stream=transcode or config.force_transcode or config.force_remux,
        )
        is_audio = item.get("Type") in AUDIO_TYPES
        is_live = item.get("Type") == "TvChannel" or bool(
            source.get("IsInfiniteStream")
        )
        if method == "Transcode" and not is_audio and not is_live:
            # The bitrate the user asked for is the budget, whether it came from
            # the context item or the setting: the server reserves its own audio
            # share off that cap, so the split is recomputed to keep audio
            # proportional to the budget rather than to the source. Nothing caps
            # this against the source bitrate — sizing a transcode down to the
            # source was only ever a way to provoke a re-encode, which
            # ``deny_video_stream_copy`` now states outright.
            #
            # Music is exempt: its transcode is already sized by
            # MusicStreamingTranscodingBitrate, and the video audio share would
            # otherwise overwrite that with an unrelated number.
            #
            # Force remux is codec-copy: do not rewrite the bitrates (that is
            # what refuses an E-AC3 copy) and do not deny copy. Transcode
            # wins when both are set.
            force_xcode = transcode or config.force_transcode
            remux_copy = config.force_remux and not force_xcode
            budget = int(profile["MaxStreamingBitrate"])
            if not remux_copy and budget < deviceprofile.UNLIMITED_BITRATE:
                url = rewrite_bitrates(url, budget, config.audio_bitrate_kbps)
            if force_xcode:
                url = deny_video_stream_copy(url)
                url = deny_audio_stream_copy(url)
    except JellyfinError as error:
        LOG.warning("play resolve failed for %s: %s", item_id, error)
        _fail(request)
        return

    # A live stream is routed like any other video (pvr sync plan P4): the
    # add-on reports the source's own clock in its state line, which is the
    # timeline the group's position is anchored on, and the engine reads the
    # member's position off that rather than off session time.
    route = tempo_route(item, method, source, live=is_live)
    LOG.info(
        "play %s via %s%s%s%s",
        item_id,
        method,
        " (live)" if is_live else "",
        " (disc image)" if method != "Transcode" and is_disc_image(source) else "",
        " (tempo)" if route else "",
    )
    # A resume point on the *resolved* item overrides the choice the user made
    # at Kodi's resume prompt: Kodi treats a resolved item that carries one as
    # a resume regardless of the resume:true|false it just passed us, and then
    # seeks — to the item's own point, or, when that point has no time on it,
    # to the bookmark in Kodi's database. Either way "Play from beginning"
    # landed back on the resume position, because build() stamps the server's
    # position on everything it builds. Nor can the point be cleared once
    # stamped, so the play route states its start position up front and 0
    # means the item is built without one.
    li = listitems.build(item, api.server, resume_seconds=start_ticks / 10_000_000)
    # Library-item paths carry the Kodi database id (plan §2 path identity);
    # stamping it on the tag links the playback to the library row for
    # widgets invoked outside a library window.
    if dbid.isdigit() and item.get("Type") in ("Movie", "Episode", "MusicVideo"):
        li.getVideoInfoTag().setDbId(int(dbid))
    elif dbid.isdigit() and is_audio:
        # setResolvedUrl replaces the library item's music tag wholesale, so
        # the song's database id has to be restated or the link back to the
        # Kodi row is lost for anything reading the tag.
        li.getMusicInfoTag().setDbId(int(dbid), "song")
    li.setPath(url)
    mime = mime_for(source, method)
    if mime:
        li.setMimeType(mime)
    li.setContentLookup(False)
    if route:
        stamp_tempo_route(li, route)
    # Free: measured identical time to first frame with 0, 2 and 20 subtitles
    # attached (4.0 s each), because Kodi fetches them only when one is
    # selected. On a transcode this is the *only* way any subtitle reaches the
    # screen — the transcoded stream carries none.
    #
    # Sidecar ones are fetched here rather than linked, because Kodi reads a
    # subtitle's language out of its filename and Jellyfin's route cannot carry
    # one (plugin/subtitles.py). That is the one place this route pays for
    # anything, which is why it is capped, short-timeout and falls back to the
    # URL.
    # Only the tracks that actually landed are attached, and only those count
    # for the ordinal mapping the stream menu reads (subtitles.localize).
    attached = streams.attached_subtitles(
        api.server, source, method, kodirpc.preferred_subtitle_language()
    )
    localized = (
        subtitles.localize(http, attached) if attached else subtitles.Localized([], [])
    )
    if localized.files:
        li.setSubtitles([path for _attachment, path in localized.files])

    play_item = play_state(
        item,
        source,
        url,
        method,
        play_session_id,
        creds.device_id,
        start_ticks / 10_000_000,
        attached=[attachment.stream_index for attachment, _path in localized.files],
        deferred=localized.deferred,
        fetchable=streams.fetchable_subtitles(api.server, source),
        request_params=request.params,
    )
    if route:
        play_item["Tempo"] = route
    if is_live:
        # The engine's spelling of live for kofin's own claim
        # (syncplay/utils.py::claim_is_live): what makes the group position
        # a source-clock anchor rather than a stream offset.
        play_item["Live"] = True
    segments = _joined_segments(segments_thread, segments_box)
    if segments is not None:
        play_item["Segments"] = segments
    if parts:
        # The rest of the item, played after this file (service/player.py
        # carries the item across them).
        play_item["Parts"] = [
            {"Id": str(part["Id"]), "Url": part_url(str(part["Id"]), request)}
            for part in parts
        ]
        play_item["PartsQueued"] = queue_parts(request, item_id, parts, api.server)
        LOG.info(
            "%d more part(s) of %s %s",
            len(parts),
            item_id,
            "queued" if play_item["PartsQueued"] else "left to the service",
        )
    state.push_play_item(play_item)

    _resolve_to(request, li, url)


def _fail(request: Request, message_id: int = 30018) -> None:
    """A failed resolve: the handle answered with nothing, and a toast that
    says why — the server, or (30720) an offline play with no download."""
    if request.handle >= 0:
        xbmcplugin.setResolvedUrl(request.handle, False, xbmcgui.ListItem())
    toast.show(settings.localized(message_id), toast.ERROR, time_ms=4000)
