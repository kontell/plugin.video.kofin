import json

import pytest
import xbmc

from kofin.service import remote
from kofin.service.remote import RemoteHandler


class FakePlaylist:
    instance = None
    types = []

    def __init__(self, playlist_type=0):
        FakePlaylist.types.append(playlist_type)
        if FakePlaylist.instance is not None:
            self.__dict__ = FakePlaylist.instance.__dict__
            return
        self.items = []
        self.position = 0
        FakePlaylist.instance = self

    def clear(self):
        self.items = []

    def add(self, url, listitem=None, index=-1):
        if index < 0:
            self.items.append(url)
        else:
            self.items.insert(index, url)

    def getposition(self):
        return self.position


class FakePlayer:
    played = []
    actions = []
    paused = False

    def play(self, item=None, listitem=None, windowed=False, startpos=-1):
        FakePlayer.played.append(item)

    def stop(self):
        FakePlayer.actions.append("stop")

    def pause(self):
        raise AssertionError("xbmc.Player.pause(): pause through kodirpc")

    def playnext(self):
        FakePlayer.actions.append("next")

    def seekTime(self, seconds):
        FakePlayer.actions.append(("seek", seconds))

    def isPlaying(self):
        return True


@pytest.fixture(autouse=True)
def fakes(monkeypatch):
    FakePlaylist.instance = None
    FakePlaylist.types = []
    FakePlayer.played = []
    FakePlayer.actions = []
    FakePlayer.paused = False
    monkeypatch.setattr("xbmc.PlayList", FakePlaylist)
    monkeypatch.setattr("xbmc.Player", FakePlayer)
    rpc = []

    def answer(query):
        payload = json.loads(query)
        rpc.append(payload)
        # Every stop and pause goes over JSON-RPC, not through the Player
        # binding, so the seam answers the player lookup they make.
        if payload["method"] == "Player.GetActivePlayers":
            return json.dumps({"result": [{"playerid": 1, "type": "video"}]})
        if payload["method"] == "Player.Stop":
            FakePlayer.actions.append("stop")
            return json.dumps({"result": "OK"})
        if payload["method"] == "Player.PlayPause":
            play = payload["params"]["play"]
            FakePlayer.actions.append(("playpause", play))
            FakePlayer.paused = not FakePlayer.paused if play == "toggle" else not play
            return json.dumps({"result": {"speed": 0 if FakePlayer.paused else 1}})
        return "{}"

    monkeypatch.setattr("xbmc.executeJSONRPC", answer)
    builtins = []
    monkeypatch.setattr("xbmc.executebuiltin", lambda c: builtins.append(c))
    return {"rpc": rpc, "builtins": builtins}


def test_play_now_respects_start_index(fakes):
    RemoteHandler().handle(
        "Play",
        {"ItemIds": ["a", "b", "c"], "StartIndex": 1, "PlayCommand": "PlayNow"},
    )
    playlist = FakePlaylist.instance
    assert len(playlist.items) == 2
    assert "id=b" in playlist.items[0] and "id=c" in playlist.items[1]
    assert FakePlayer.played  # playback started


def test_play_next_inserts_after_current(fakes):
    playlist = FakePlaylist()
    playlist.items = ["one", "two"]
    playlist.position = 0
    RemoteHandler().handle("Play", {"ItemIds": ["x"], "PlayCommand": "PlayNext"})
    assert "id=x" in playlist.items[1]
    assert not FakePlayer.played


def test_playstate_commands(fakes):
    handler = RemoteHandler()
    handler.handle("Playstate", {"Command": "Stop"})
    handler.handle("Playstate", {"Command": "Pause"})
    handler.handle("Playstate", {"Command": "Seek", "SeekPositionTicks": 300_000_000})
    assert FakePlayer.actions == ["stop", ("playpause", False), ("seek", 30.0)]


@pytest.mark.parametrize(
    "paused, command, after",
    [
        (True, "Pause", True),
        (False, "Pause", True),
        (False, "Unpause", False),
        (True, "Unpause", False),
        (False, "PlayPause", True),
        (True, "PlayPause", False),
    ],
)
def test_pause_and_unpause_ask_for_a_state_and_only_play_pause_toggles(
    fakes, paused, command, after
):
    """jellyfin-web sends Pause and Unpause from media keys and the system's
    media controls, whatever Kodi is doing."""
    FakePlayer.paused = paused

    RemoteHandler().handle("Playstate", {"Command": command})

    assert FakePlayer.paused is after
    sent = {"Pause": False, "Unpause": True, "PlayPause": "toggle"}[command]
    assert FakePlayer.actions == [("playpause", sent)]


def test_general_volume_and_navigation(fakes):
    handler = RemoteHandler()
    handler.handle(
        "GeneralCommand", {"Name": "SetVolume", "Arguments": {"Volume": "55"}}
    )
    assert fakes["rpc"][0]["method"] == "Application.SetVolume"
    assert fakes["rpc"][0]["params"]["volume"] == 55
    handler.handle("GeneralCommand", {"Name": "MoveUp"})
    assert "Action(up)" in fakes["builtins"]
    handler.handle("GeneralCommand", {"Name": "GoHome"})
    assert "ActivateWindow(Home)" in fakes["builtins"]


def test_every_advertised_command_has_an_effect(fakes, monkeypatch):
    """The capability list is what the server shows a remote, so a name on
    it has to reach Kodi: a builtin, a JSON-RPC call or a toast. A name that
    only logs, or falls through, is a control that does nothing."""
    from kofin.service.main import CAPABILITIES

    toasts = []
    monkeypatch.setattr(
        remote.toast, "show", lambda *args, **kwargs: toasts.append(args)
    )
    names = set(CAPABILITIES["SupportedCommands"].split(","))
    # Play and Playstate are message types of their own, and PlayNext is a
    # command of the Play message.
    general = names - {"Play", "Playstate", "PlayNext"}
    handler = RemoteHandler()
    for name in sorted(general):
        seen = (len(fakes["builtins"]), len(fakes["rpc"]), len(toasts))
        handler.handle("GeneralCommand", {"Name": name, "Arguments": {}})
        assert (len(fakes["builtins"]), len(fakes["rpc"]), len(toasts)) != seen, name


def test_unknown_messages_are_unhandled_but_safe(fakes):
    assert RemoteHandler().handle("LibraryChanged", {}) is False
    assert RemoteHandler().handle("GeneralCommand", {"Name": "Zap"}) is True


class RecordingManager:
    """Stands in for the SyncPlay manager's on_notification entry point."""

    def __init__(self):
        self.notifications = []

    def on_notification(self, message_type, data):
        self.notifications.append((message_type, data))


def test_syncplay_messages_route_to_the_manager(fakes):
    handler = RemoteHandler()
    manager = RecordingManager()
    handler.syncplay = manager

    command = {"Command": "Unpause", "GroupId": "g1"}
    update = {"Type": "PlayQueue", "GroupId": "g1"}
    assert handler.handle("SyncPlayCommand", command) is True
    assert handler.handle("SyncPlayGroupUpdate", update) is True

    # Enqueue-only, order preserved — the websocket thread never blocks.
    assert manager.notifications == [
        ("SyncPlayCommand", command),
        ("SyncPlayGroupUpdate", update),
    ]


def test_syncplay_messages_without_manager_are_claimed_and_dropped(fakes):
    handler = RemoteHandler()
    assert handler.handle("SyncPlayCommand", {"Command": "Pause"}) is True
    assert handler.handle("SyncPlayGroupUpdate", {"Type": "GroupJoined"}) is True


# --- server-supplied numbers --------------------------------------------------


def test_junk_numbers_from_the_server_do_not_raise():
    """These arrive over the websocket from the server, and a non-numeric
    value must not raise out of the handler."""
    from kofin.service.remote import _as_int

    assert _as_int("12") == 12
    assert _as_int(None) == 0
    assert _as_int("") == 0
    assert _as_int("not-a-number") == 0
    assert _as_int({"nested": "object"}) == 0
    assert _as_int(None, 5000) == 5000


def test_a_junk_start_index_plays_from_the_beginning(monkeypatch):
    """_play slices the queue with it, so a bad value must not cost the whole
    command — nor slice from the end with a negative."""
    from kofin.service.remote import RemoteHandler

    played = []

    class FakePlaylist:
        def clear(self):
            pass

        def add(self, url, index=None):
            played.append(url)

        def getposition(self):
            return 0

    monkeypatch.setattr("xbmc.PlayList", lambda kind: FakePlaylist())
    monkeypatch.setattr(
        "xbmc.Player", lambda: type("P", (), {"play": lambda s, p: None})()
    )

    handler = RemoteHandler()
    handler._play(
        {"ItemIds": ["a", "b"], "StartIndex": "junk", "PlayCommand": "PlayNow"}
    )
    assert len(played) == 2

    played.clear()
    handler._play({"ItemIds": ["a", "b"], "StartIndex": -5, "PlayCommand": "PlayNow"})
    assert len(played) == 2
    # Whoever sent the command may not be at this Kodi: nothing asks.
    assert all("unattended=1" in url for url in played)


# --- the start-position seek leaves the websocket thread ---------------------


class _QuickMonitor:
    def waitForAbort(self, seconds=0):
        import time

        time.sleep(0.005)
        return False


def test_play_now_with_a_start_position_returns_before_the_seek(fakes, monkeypatch):
    """The seek waits for the player to come up — on its own thread, so the
    websocket thread that delivered the command is free for the next one.
    Here the player is not up until the test says so."""
    import threading

    monkeypatch.setattr("xbmc.Monitor", _QuickMonitor)
    up = threading.Event()
    monkeypatch.setattr(FakePlayer, "isPlaying", lambda self: up.is_set())

    handler = RemoteHandler()
    handler.handle(
        "Play",
        {"ItemIds": ["a"], "PlayCommand": "PlayNow", "StartPositionTicks": 50_000_000},
    )

    assert FakePlayer.played  # started at once
    assert FakePlayer.actions == []  # and the seek is still waiting
    assert handler._seek_thread is not None and handler._seek_thread.is_alive()

    up.set()
    handler._seek_thread.join(2)
    assert FakePlayer.actions == [("seek", 5.0)]


def test_play_now_without_a_start_position_starts_no_thread(fakes):
    handler = RemoteHandler()
    handler.handle("Play", {"ItemIds": ["a"], "PlayCommand": "PlayNow"})
    assert handler._seek_thread is None
    assert FakePlayer.actions == []


def test_remote_play_of_a_song_uses_the_music_queue(fakes, monkeypatch):
    """Remote Play carries ids and no media kind, so the mapping database
    tells a song from a video."""
    monkeypatch.setattr(remote, "_is_audio", lambda item_id: item_id == "song-1")

    RemoteHandler().handle("Play", {"ItemIds": ["song-1"], "PlayCommand": "PlayNow"})
    assert FakePlaylist.types[-1] == xbmc.PLAYLIST_MUSIC

    FakePlaylist.instance = None
    FakePlaylist.types = []
    RemoteHandler().handle("Play", {"ItemIds": ["movie-1"], "PlayCommand": "PlayNow"})
    assert FakePlaylist.types[-1] == xbmc.PLAYLIST_VIDEO


def test_an_unreadable_mapping_keeps_the_video_queue(fakes, monkeypatch):
    """The mapping is a convenience, not a dependency: no row, no database,
    anything at all -- the queue is the video one."""

    def explode(item_id):
        raise RuntimeError("no database")

    monkeypatch.setattr(remote, "_is_audio", remote._is_audio)
    monkeypatch.setattr(
        "kofin.sync.private.Database", lambda *a, **k: (_ for _ in ()).throw(explode)
    )
    RemoteHandler().handle("Play", {"ItemIds": ["x"], "PlayCommand": "PlayNow"})
    assert FakePlaylist.types[-1] == xbmc.PLAYLIST_VIDEO
