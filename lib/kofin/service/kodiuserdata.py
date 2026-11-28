"""Kodi-side watched / resume changes pushed back to Jellyfin.

Kodi's own context items — "Mark as watched", "Mark as unwatched", "Reset
resume position" — write straight into MyVideos and announce
``VideoLibrary.OnUpdate`` in one of two shapes::

    play count   {"item": {"id": 5910, "type": "episode"}, "playcount": 1}
    resume reset {"id": 5910, "type": "episode"}

The flat one carries identity and nothing else, and Kodi emits it for a change
of art or title as well as for its resume-bookmark delete
(``UpdateArtForItem``, ``UpdateFanart``, ``UpdateMovieTitle``,
``UpdateVideoSortTitle``). So the position is read back out of Kodi: a row
that still holds one was not reset, and a row that holds none is queued as
reset whatever kofin last filed on it, since Kodi's player writes its bookmark
at a stop before the pass has filed the play.

Kofin's own writes announce too, and ``Store.is_echo`` filters out the echo
of a write still in flight. A play count it does not recognise is the viewer's
only while Kodi's row still holds it and it differs from what kofin last wrote
to the row (``Store.written_userdata``): an announcement handled after a
later write to the row, or late after kofin's own, is neither. The viewer's
edits are queued durably in kofin.db for the server, where a pass's commit
cannot drop them.

A row of kofin's own listings is in no library. A Kodi with the
``file_events`` feature announces what those items do to it by its URL, as
``Files.OnPlayCountChanged`` and ``Files.OnResumePointChanged``; one without it
announces nothing::

    play count   {"file": "plugin://…?mode=play&id=…", "playcount": 1}
    resume reset {"file": "…", "resume": {"position": 0.0, "total": 0.0}}

The server alone holds that row's state, so the edit goes straight to it. Kodi
announces what a playback makes of the row the same way, and a library row's
change by its ``/native/`` URL beside its ``OnUpdate``: neither is an edit
here.
"""

import queue
import threading
import time
from typing import Any, Callable, NamedTuple, Optional, Union

import xbmc

from kofin.core import kodirpc, settings, state, toast
from kofin.core.api import Api
from kofin.core.http import JellyfinError
from kofin.core.log import Logger
from kofin.core.urls import BASE_URL, row_item_id

LOG = Logger(__name__)

JsonDict = dict[str, Any]

UPDATE_PLAYCOUNT = "playcount"
UPDATE_RESUME = "resume"

# Kodi media types that have both a kofin.db mapping and a Jellyfin user-data
# record. Music is absent: AudioLibrary.OnUpdate is a different announcement
# and Kodi has no watched/resume UI for songs.
WATCHED_MEDIA = ("movie", "episode", "musicvideo")

# How long a change of a row that is playing is held, for the end of the
# playback to show whose it is (Player.playback_over).
PLAYBACK_HOLD = 2.0

# How long a listing that is loading is waited for before it is left as it is.
RELIST_WAIT = 10.0
RELIST_POLL = 0.1


class RowEdit(NamedTuple):
    """A change of a listing row, heard at ``heard``; ``played`` is None for a
    resume reset. ``over`` is set once the row's playback has ended, None when
    it has none: a viewer's edit, unless that end follows."""

    item_id: str
    played: Optional[bool]
    heard: float = 0.0
    over: Optional[threading.Event] = None


Update = tuple[str, int, str, int]
Job = Union[Update, RowEdit]


def parse_update(data: JsonDict) -> Optional[tuple[str, int, str, int]]:
    """``(kind, kodi id, media type, play count)`` for an OnUpdate payload.

    ``kind`` is :data:`UPDATE_PLAYCOUNT` (the nested shape, carrying a new
    play count) or :data:`UPDATE_RESUME` (the flat shape); the play count is 0
    for the latter. None for every announcement kofin does not act on — a
    library add, an unmapped media type, a malformed payload.
    """
    item = data.get("item")
    if isinstance(item, dict):
        kodi_id, media = item.get("id"), item.get("type")
        playcount = data.get("playcount")
        if not isinstance(playcount, int):
            return None  # a library add or metadata refresh, not a watch state
        kind = UPDATE_PLAYCOUNT
    else:
        kodi_id, media = data.get("id"), data.get("type")
        playcount, kind = 0, UPDATE_RESUME
    if not isinstance(kodi_id, int) or media not in WATCHED_MEDIA:
        return None
    return kind, kodi_id, str(media), playcount


def parse_row(data: JsonDict) -> Optional[RowEdit]:
    """The change a ``Files`` payload makes of a listing row. None for any other
    file, a resume point set rather than reset, or a malformed payload."""
    item_id = row_item_id(str(data.get("file") or ""))
    if not item_id:
        return None
    playcount = data.get("playcount")
    if isinstance(playcount, int):
        return RowEdit(item_id, playcount > 0)
    resume = data.get("resume")
    if isinstance(resume, dict) and resume.get("position") == 0:
        return RowEdit(item_id, None)
    return None


class KodiUserData:
    """Applies Kodi-side watched/resume changes to the Jellyfin server.

    Work runs on one worker thread, so the JSON-RPC read, the kofin.db write
    and the server call stay off Kodi's notification thread, where the
    announcements arrive; marking a whole season watched fires one
    announcement per episode.

    ``playback_over`` is the player's (Player.playback_over).
    """

    def __init__(
        self,
        api: Api,
        playback_over: Callable[
            [str], Optional[threading.Event]
        ] = lambda item_id: None,
    ) -> None:
        self.api = api
        self._playback_over = playback_over
        # When the server took an edit the listing on screen may lack (_relist).
        self._taken: Optional[float] = None
        self._queue: queue.Queue[Optional[Job]] = queue.Queue()
        self._worker: Optional[threading.Thread] = None
        self._lock = threading.Lock()

    def submit(self, data: JsonDict) -> None:
        """Queue an OnUpdate payload; ignores what kofin does not act on."""
        parsed = parse_update(data)
        if parsed is not None:
            self._enqueue(parsed)

    def submit_row(self, data: JsonDict) -> None:
        """Queue a ``Files`` payload; ignores what is no change of a listing
        row, or is one a playback that has just ended made."""
        edit = parse_row(data)
        if edit is None:
            return
        over = self._playback_over(edit.item_id)
        if over is None or not over.is_set():
            self._enqueue(edit._replace(heard=time.monotonic(), over=over))

    def _enqueue(self, job: Job) -> None:
        with self._lock:
            if self._worker is None:
                # Started on the first announcement worth acting on: most
                # sessions never see one, and a parked thread that never wakes
                # still has to be joined on every service restart.
                self._worker = threading.Thread(target=self._run, name="kofin-userdata")
                self._worker.daemon = True
                self._worker.start()
        self._queue.put(job)

    def stop(self) -> None:
        with self._lock:
            worker = self._worker
            self._worker = None
        if worker is None:
            return
        self._queue.put(None)
        worker.join(timeout=10)
        if worker.is_alive():  # pragma: no cover - watchdog only
            LOG.warning("kodi userdata worker did not stop within deadline")

    def _run(self) -> None:
        while True:
            job = self._queue.get()
            if job is None:
                return
            try:
                try:
                    if isinstance(job, RowEdit):
                        self._apply_row(job)
                    else:
                        self._apply_update(job)
                finally:
                    self._relist()
            except Exception:
                LOG.exception("kodi userdata push failed")

    def _apply_update(self, update: Update) -> None:
        try:
            self._apply(*update)
        except JellyfinError as error:
            LOG.debug("userdata push failed (%s); parking it for replay", error)
            self._park(*update)

    def _park(self, kind: str, kodi_id: int, media: str, playcount: int) -> None:
        try:
            from kofin.downloads import pending
            from kofin.service.libraryclaim import mapped_jellyfin_id

            jellyfin_id = mapped_jellyfin_id(kodi_id, media)
            if not jellyfin_id:
                return
            if kind == UPDATE_PLAYCOUNT:
                pending.enqueue(jellyfin_id, media, played=playcount > 0)
            else:
                pending.enqueue(jellyfin_id, media, position_ticks=0)
        except Exception:  # pragma: no cover - defensive
            LOG.exception("could not park userdata for replay")

    def _apply(self, kind: str, kodi_id: int, media: str, playcount: int) -> None:
        from kofin.sync.backends.api.identity import current_store, mapped_item

        item_id = mapped_item(kodi_id, media)
        if not item_id:
            return
        store = current_store()
        if kind == UPDATE_PLAYCOUNT:
            if store.is_echo(item_id, "playcount", playcount):
                return
            current = kodirpc.playcount(kodi_id, media)
            if current is None:
                # The pass reads the row, and decides (patch.local_edits).
                store.invalidate([item_id])
                return
            if bool(current) != bool(playcount):
                return
            written = store.written_userdata(item_id)
            if written is not None and bool(written.get("playcount")) == bool(
                playcount
            ):
                return
            store.local(item_id, {"playcount": playcount})
        else:
            position = kodirpc.resume_seconds(kodi_id, media)
            if position is None or position:
                return
            if store.is_echo(item_id, "resume", {"position": position}):
                return
            store.local(item_id, {"position": position})

    def _apply_row(self, edit: RowEdit) -> None:
        held = edit.heard + PLAYBACK_HOLD - time.monotonic()
        if edit.over is not None and edit.over.wait(max(held, 0.0)):
            LOG.debug("row change of %s is its playback's", edit.item_id)
            return
        LOG.debug("row edit of %s: played=%s", edit.item_id, edit.played)
        try:
            if edit.played is None:
                self.api.set_resume_position(edit.item_id, 0)
            elif edit.played:
                self.api.mark_played(edit.item_id)
            else:
                self.api.mark_unplayed(edit.item_id)
        except JellyfinError as error:
            LOG.warning("row edit of %s failed: %s", edit.item_id, error)
            toast.show(settings.localized(30507), toast.ERROR)
            return
        self._taken = time.monotonic()

    def _relist(self) -> None:
        """Have the listing on screen show what the server has taken, once no
        more is queued.

        Kodi lists the container again as its own job ends, ahead of the
        announcement, so that listing is usually of the state before. It also
        drops a refresh that comes while the container loads, so a load is
        waited for, and the listing it ends in asked for again only when it
        began too early.
        """
        if self._taken is None:
            return
        deadline = time.monotonic() + RELIST_WAIT
        stamp = "Container.Property(%s)" % state.PROP_LISTED
        while self._queue.empty():
            ours = xbmc.getInfoLabel("Container.FolderPath").startswith(BASE_URL)
            listed = xbmc.getInfoLabel(stamp) if ours else ""
            if listed and float(listed) < self._taken:
                xbmc.executebuiltin("Container.Refresh")
            if listed or not ours or time.monotonic() >= deadline:
                self._taken = None
                return
            time.sleep(RELIST_POLL)
