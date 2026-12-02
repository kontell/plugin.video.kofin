"""Protocol behaviour tests for the SyncPlay manager, mirroring the
client requirements of SYNCPLAY.md (§2 negotiation, §5.1 command gating,
§5.3 queue idempotency, §5.4 snapshots, §6 versioning, §9 membership
lifecycle), plus the kicked probe, the group flag and the Hello transport."""

import threading
from contextlib import contextmanager

import pytest

import kofin.syncplay.holds as holds_module
import kofin.syncplay.manager as manager_module
import kofin.syncplay.playback as playback_module
from kofin.syncplay import utils
from kofin.syncplay.manager import SyncPlayManager
from tests.unit.fakes import (
    FakeAddon,
    FakeWindow,
    InstantEvent,
    player_ops_rpc,
    refused_modal,
)


def now_iso(delta_ms=0):
    return utils.to_iso(utils.local_ms() + delta_ms)


class FakePlayer:
    def __init__(self):
        self.paused = False
        self.playing = False
        self.position = 0.0
        self.syncplay_group_active = False
        self.item = None  # the claimed play state (current_item())

    def getTime(self):
        if not self.playing:
            raise RuntimeError("not playing")

        return self.position

    def isPlaying(self):
        return self.playing

    def isPlayingAudio(self):
        return False

    def current_item(self):
        return self.item

    def pause(self):
        self.paused = not self.paused

    def seekTime(self, seconds):
        self.position = seconds

    def stop(self):
        self.playing = False

    def play(self, *args, **kwargs):
        self.playing = True


class Recorder:
    def __init__(self, results=None):
        self.calls = []
        self.results = results or {}

    def __call__(self, name, *args):
        self.calls.append((name,) + args)
        return self.results.get(name)

    def named(self, name):
        return [c for c in self.calls if c[0] == name]


class FakeProviders:
    """The provider seam as _start_item drives it, recording the asked ticks."""

    def __init__(self, ticks=None, runtime_ticks=None):
        self.ticks = ticks if ticks is not None else []
        self.runtime_ticks = runtime_ticks  # None: the provider cannot say

    def play_target(self, key, start_ticks, provider="jellyfin"):
        self.ticks.append(start_ticks)
        target = {"url": "plugin://plugin.video.kofin/?mode=play", "audio": False}
        if self.runtime_ticks is not None:
            target["runtime_ticks"] = self.runtime_ticks
        return target

    resolved = None  # what resolve_kodi_id answers (the mapping)

    def resolve_kodi_id(self, kodi_id, media):
        return self.resolved

    def is_delegated(self, name):
        return False


class InertTimer:
    """threading.Timer stand-in: what was armed is recorded, nothing fires."""

    armed = []

    def __init__(self, delay, func, args=()):
        InertTimer.armed.append((delay, func, args))
        self.daemon = True

    def start(self):
        pass

    def cancel(self):
        pass

    def is_alive(self):
        return False


@pytest.fixture
def timers(monkeypatch):
    """For tests that run the real _start_item: its 45 s load watchdog is
    recorded, not armed, so it can be asserted on and cannot fire after
    teardown."""
    InertTimer.armed = []
    monkeypatch.setattr(manager_module.threading, "Timer", InertTimer)
    return InertTimer.armed


@pytest.fixture(autouse=True)
def kodi_fakes(monkeypatch):
    FakeAddon.store = {}
    FakeWindow.store = {}
    monkeypatch.setattr("xbmcaddon.Addon", FakeAddon)
    monkeypatch.setattr("xbmcgui.Window", FakeWindow)


# --- teardown must not wait on the server ------------------------------------


def test_stop_leaves_the_group_when_the_server_is_reachable(manager, monkeypatch):
    join(manager)
    monkeypatch.setattr(manager_module.state, "is_offline", lambda: False)

    manager.stop()

    assert len(manager._api_raw.named("syncplay_leave")) == 1
    assert manager.group is None


def test_stop_skips_the_leave_when_the_server_is_away(manager, monkeypatch):
    """The leave is a courtesy: against a server that vanished without
    closing the socket it holds Service.stop past Kodi's five-second grace,
    so offline it is not sent."""
    join(manager)
    monkeypatch.setattr(manager_module.state, "is_offline", lambda: True)

    manager.stop()

    assert manager._api_raw.named("syncplay_leave") == []
    assert manager.group is None  # left locally all the same


def test_stop_without_leave_hands_the_group_to_the_next_generation(
    manager, monkeypatch
):
    """A service restarted in place keeps its membership: no leave is sent
    and the group id is published for the next generation; a stop that
    leaves clears it."""
    join(manager)
    monkeypatch.setattr(manager_module.state, "is_offline", lambda: False)
    published = []
    monkeypatch.setattr(
        manager_module.state, "publish_syncplay_group", published.append
    )
    monkeypatch.setattr(
        manager_module.state, "clear_syncplay_group", lambda: published.append("")
    )

    manager.stop(leave=False)

    assert manager._api_raw.named("syncplay_leave") == []
    assert published == ["g1"]
    assert manager.group is None


def test_stop_that_leaves_still_hands_the_group_over(manager, monkeypatch):
    """A disable or an update stops the service like a quit; the courtesy
    leave is sent and the group id is still handed to the generation that
    starts seconds later in the same Kodi process."""
    join(manager)
    monkeypatch.setattr(manager_module.state, "is_offline", lambda: False)
    published = []
    monkeypatch.setattr(
        manager_module.state, "publish_syncplay_group", published.append
    )
    monkeypatch.setattr(
        manager_module.state, "clear_syncplay_group", lambda: published.append("")
    )

    manager.stop()

    assert len(manager._api_raw.named("syncplay_leave")) == 1
    assert published == ["g1"]


def test_stop_outside_a_group_clears_the_handed_group(manager, monkeypatch):
    published = []
    monkeypatch.setattr(
        manager_module.state, "publish_syncplay_group", published.append
    )
    monkeypatch.setattr(
        manager_module.state, "clear_syncplay_group", lambda: published.append("")
    )

    manager.stop()

    assert published == [""]


def test_an_adopted_group_is_rejoined_on_the_first_connect(manager, monkeypatch):
    manager.adopt_group("g9")
    monkeypatch.setattr(manager, "list_groups", lambda: [{"GroupId": "g9"}])

    manager._on_ws_connected()

    joins = manager._api_raw.named("syncplay_join")
    assert len(joins) == 1 and joins[0][1] == "g9"
    # Once: the next connect of this generation is an ordinary one.
    manager._on_ws_connected()
    assert len(manager._api_raw.named("syncplay_join")) == 1


def test_an_adopted_group_that_is_gone_is_said(manager, monkeypatch):
    toasts = []
    manager._toast = lambda message, **kw: toasts.append(message)
    monkeypatch.setattr(manager_module.settings, "localized", lambda sid: "S%d" % sid)
    manager.adopt_group("g9")
    monkeypatch.setattr(manager, "list_groups", lambda: [])

    manager._on_ws_connected()

    assert manager._api_raw.named("syncplay_join") == []
    assert toasts == ["S30571"]


def test_stop_survives_a_refused_leave(manager, monkeypatch):
    join(manager)
    monkeypatch.setattr(manager_module.state, "is_offline", lambda: False)

    def refuse(name, *args):
        raise manager_module.JellyfinError("gone")

    manager._api_raw = refuse

    manager.stop()

    assert manager.group is None


@pytest.fixture
def manager():
    m = SyncPlayManager(None, FakePlayer())
    m.halted = InstantEvent()
    # Deterministic tests: run posted work inline, silence UI, stub REST.
    m._post = lambda func, *args: func(*args)
    m._toast = lambda *a, **k: None
    m.enabled = lambda: True  # the fake settings store is empty
    m._api = Recorder()
    m._api_raw = Recorder()
    m.playback.play_item = lambda target: None
    m.playback.prepare_ready = lambda: None
    m.playback.start_loop = lambda: None

    yield m

    m.timesync = None
    m._running = False
    m._inbox.put(None)
    m._dispatcher.join(timeout=2)


def join(manager, protocol_version=2, version=1, group_id="g1"):
    info = {
        "GroupId": group_id,
        "GroupName": "movie night",
        "State": "Idle",
        "Participants": ["alice", "bob"],
    }

    if protocol_version >= 2:
        info["ProtocolVersion"] = protocol_version

    manager._handle_group_update(
        {
            "GroupId": group_id,
            "Type": "GroupJoined",
            "Data": info,
            "StateVersion": version,
        }
    )
    # Don't let the real TimeSync thread run in unit tests.
    if manager.timesync is not None:
        manager.timesync.stop()
        manager.timesync = None


def make_queue(
    version=2,
    items=(("item-1", "pl-1"),),
    index=0,
    playing=False,
    last_update=None,
    start_ticks=0,
):
    return {
        "GroupId": "g1",
        "Type": "PlayQueue",
        "StateVersion": version,
        "Data": {
            "Reason": "NewPlaylist",
            "LastUpdate": last_update or now_iso(),
            "Playlist": [{"ItemId": item, "PlaylistItemId": pl} for item, pl in items],
            "PlayingItemIndex": index,
            "StartPositionTicks": start_ticks,
            "IsPlaying": playing,
        },
    }


class TestJoin:
    def test_join(self, manager):
        join(manager)
        assert manager.in_group()
        assert manager.group["GroupName"] == "movie night"

    def test_v2_detected(self, manager):
        join(manager, protocol_version=2)
        assert manager.protocol_version == 2

    def test_v1_absence_of_field(self, manager):
        join(manager, protocol_version=1)
        assert manager.protocol_version == 1

    def test_participants_fallback(self, manager):
        join(manager, protocol_version=1)
        assert manager.members == ["alice", "bob"]

    def test_join_drives_group_flag(self, manager):
        # Play Next is withheld while the flag is up.
        assert manager.player.syncplay_group_active is False
        join(manager)
        assert manager.player.syncplay_group_active is True

    def test_leave_clears_group_flag(self, manager):
        join(manager)
        manager._leave_locally()
        assert manager.player.syncplay_group_active is False
        assert not manager.in_group()


class TestCommandGating:
    def test_stale_version_discarded(self, manager):
        join(manager, version=5)
        scheduled = []
        manager.playback.schedule = scheduled.append

        manager._handle_command(
            {
                "Command": "Unpause",
                "When": now_iso(500),
                "EmittedAt": now_iso(),
                "PositionTicks": 0,
                "PlaylistItemId": None,
                "StateVersion": 4,
            }
        )
        assert scheduled == []

    def test_pre_join_command_discarded(self, manager):
        join(manager)
        scheduled = []
        manager.playback.schedule = scheduled.append

        manager._handle_command(
            {
                "Command": "Unpause",
                "When": now_iso(500),
                "EmittedAt": now_iso(-30000),  # 30s before join
                "PositionTicks": 0,
                "PlaylistItemId": None,
            }
        )
        assert scheduled == []

    def test_item_mismatch_discarded(self, manager):
        join(manager)
        manager.current_playlist_item_id = "pl-1"
        scheduled = []
        manager.playback.schedule = scheduled.append

        manager._handle_command(
            {
                "Command": "Seek",
                "When": now_iso(500),
                "EmittedAt": now_iso(),
                "PositionTicks": 0,
                "PlaylistItemId": "pl-OTHER",
            }
        )
        assert scheduled == []
        # §6: a command for an item we don't have means a missed queue
        # update — a v2 member reconciles via a snapshot.
        assert manager._api.named("syncplay_snapshot")

    def test_stop_bypasses_item_check(self, manager):
        join(manager)
        manager.current_playlist_item_id = "pl-1"
        scheduled = []
        manager.playback.schedule = scheduled.append

        manager._handle_command(
            {
                "Command": "Stop",
                "When": now_iso(100),
                "EmittedAt": now_iso(),
                "PositionTicks": 0,
                "PlaylistItemId": "pl-OTHER",
            }
        )
        assert len(scheduled) == 1

    def test_valid_command_scheduled(self, manager):
        join(manager)
        manager.current_playlist_item_id = "pl-1"
        scheduled = []
        manager.playback.schedule = scheduled.append

        manager._handle_command(
            {
                "Command": "Pause",
                "When": now_iso(200),
                "EmittedAt": now_iso(),
                "PositionTicks": 1000,
                "PlaylistItemId": "pl-1",
            }
        )
        assert len(scheduled) == 1

    def test_a_transport_command_is_not_applied_to_a_held_local_start(self, manager):
        """A member that opens a new video over the group holds its start
        while it proposes it; the player is on the new file, but the queue
        still names the old item, so the old item's Unpause/Seek matches
        current_playlist_item_id. It must not reach the held file — its
        position goes to the group with the proposal."""
        join(manager)
        manager.current_playlist_item_id = "pl-1"
        manager.holds._hold = {
            "transition": True,
            "proposed": False,
            "item_id": None,
            "at": utils.local_ms(),
        }
        scheduled = []
        manager.playback.schedule = scheduled.append

        for name in ("Unpause", "Seek", "Pause"):
            manager._handle_command(
                {
                    "Command": name,
                    "When": now_iso(200),
                    "EmittedAt": now_iso(),
                    "PositionTicks": 9_000_000_000,  # the old item's position
                    "PlaylistItemId": "pl-1",
                }
            )
        assert scheduled == []

        # A group Stop still reaches the player: it is not a position command,
        # and the held file is not spared a real stop.
        manager._handle_command(
            {
                "Command": "Stop",
                "When": now_iso(100),
                "EmittedAt": now_iso(),
                "PositionTicks": 0,
                "PlaylistItemId": "pl-1",
            }
        )
        assert len(scheduled) == 1

    def test_a_held_command_for_another_item_still_reconciles(self, manager):
        """The hold guard only spares the item being replaced. A command for a
        different queue item while a start is held is still a missed queue
        update: it reconciles via a snapshot rather than being swallowed, so
        the member cannot stay split from the group."""
        join(manager)
        manager.current_playlist_item_id = "pl-1"
        manager.holds._hold = {
            "transition": True,
            "proposed": False,
            "item_id": None,
            "at": utils.local_ms(),
        }
        scheduled = []
        manager.playback.schedule = scheduled.append

        manager._handle_command(
            {
                "Command": "Unpause",
                "When": now_iso(200),
                "EmittedAt": now_iso(),
                "PositionTicks": 0,
                "PlaylistItemId": "pl-OTHER",
            }
        )
        assert scheduled == []
        assert manager._api.named("syncplay_snapshot")


class TestPlayQueue:
    @staticmethod
    def _claiming_start(manager, started):
        """Production _start_item writes the playing-item identity before
        play_item; queue tests that stub it have to do the same or the
        same-item return never fires."""

        def fake_start(item_id, playlist_item_id, provider="jellyfin"):
            started.append((item_id, playlist_item_id))
            manager.current_item_id = item_id
            manager.current_playlist_item_id = playlist_item_id
            manager.phase = "synced"

        manager._start_item = fake_start

    def test_queue_starts_item(self, manager):
        join(manager)
        started = []
        manager._start_item = lambda i, p, prov=None: started.append((i, p))

        manager._handle_group_update(make_queue())
        assert started == [("item-1", "pl-1")]
        assert manager.queue == [("item-1", "pl-1", "jellyfin")]

    def test_stale_last_update_ignored(self, manager):
        join(manager)
        started = []
        self._claiming_start(manager, started)

        first = make_queue(last_update=now_iso())
        manager._handle_group_update(first)
        # A genuine redelivery: same queue, same playing item, same LastUpdate.
        second = make_queue(last_update=first["Data"]["LastUpdate"])
        manager._handle_group_update(second)

        assert started == [("item-1", "pl-1")]

    def test_stale_last_update_still_applies_an_item_advance(self, manager):
        """A NextItem advance carries the *same* LastUpdate as the update before
        it -- LastUpdate timestamps the queue, and advancing does not change the
        queue's contents -- and still loads the new item.
        """
        join(manager)
        started = []
        self._claiming_start(manager, started)

        first = make_queue(last_update=now_iso())
        manager._handle_group_update(first)
        advance = make_queue(
            items=(("item-2", "pl-2"),),
            last_update=first["Data"]["LastUpdate"],
        )
        manager._handle_group_update(advance)

        assert started == [("item-1", "pl-1"), ("item-2", "pl-2")]

    def test_an_older_update_never_moves_the_item(self, manager):
        """A strictly older update is a stale delivery. LastUpdate is the
        queue version, so equality is not stale -- but going backwards is.
        """
        join(manager)
        started = []
        self._claiming_start(manager, started)

        first = make_queue(last_update="2026-08-31T12:00:10.000Z")
        manager._handle_group_update(first)
        older = make_queue(
            items=(("item-0", "pl-0"),),
            last_update="2026-08-31T12:00:00.000Z",
        )
        manager._handle_group_update(older)

        assert started == [("item-1", "pl-1")]

    def test_tail_only_change_does_not_restart(self, manager):
        join(manager)
        started = []

        def fake_start(item_id, playlist_item_id, provider="jellyfin"):
            started.append((item_id, playlist_item_id))
            manager.current_item_id = item_id
            manager.current_playlist_item_id = playlist_item_id

        manager._start_item = fake_start

        manager._handle_group_update(make_queue())
        manager.phase = "synced"  # simulate having started
        manager._handle_group_update(
            make_queue(
                items=(("item-1", "pl-1"), ("item-9", "pl-9")),
                last_update=now_iso(1000),
            )
        )
        assert started == [("item-1", "pl-1")]

    def test_empty_queue_detaches(self, manager):
        join(manager)
        manager._start_item = lambda i, p, prov=None: None
        manager._handle_group_update(make_queue())
        manager.phase = "synced"

        manager._handle_group_update(
            make_queue(items=(), index=-1, last_update=now_iso(1000))
        )
        assert manager.phase == "idle"
        assert manager.current_playlist_item_id is None


class TestPlayQueueVersioning:
    def test_stale_version_ignored(self, manager):
        join(manager, version=5)
        started = []
        manager._start_item = lambda i, p, prov=None: started.append((i, p))

        manager._handle_group_update(make_queue(version=3))
        assert started == []


class TestSnapshot:
    def snapshot(self, version=4, playing=False, state="Paused", when=None):
        return {
            "GroupId": "g1",
            "Type": "StateSnapshot",
            "StateVersion": version,
            "Data": {
                "GroupName": "movie night",
                "State": state,
                "PlayQueue": make_queue()["Data"],
                "PositionTicks": 50000000,
                "When": when or now_iso(),
                "IsPlaying": playing,
                "Members": [{"UserName": "alice"}],
            },
        }

    def test_snapshot_applies_queue_and_state(self, manager):
        join(manager)
        started = []
        manager._start_item = lambda i, p, prov=None: started.append((i, p))

        manager._handle_group_update(self.snapshot())

        # The queue triggered a load; the synthetic command is suppressed
        # while loading (the ready flow converges instead).
        assert started == [("item-1", "pl-1")]
        assert manager.group_state == "Paused"
        assert manager.last_snapshot_at > 0

    def test_snapshot_synthetic_command_when_not_loading(self, manager):
        join(manager)
        manager._start_item = lambda i, p, prov=None: None
        scheduled = []
        manager.playback.schedule = scheduled.append

        manager._handle_group_update(self.snapshot(playing=True, state="Playing"))
        # Simulate: the item is already loaded and synced.
        manager.phase = "synced"
        manager.current_playlist_item_id = "pl-1"

        snap = self.snapshot(version=5, playing=True, state="Playing")
        snap["Data"]["PlayQueue"]["LastUpdate"] = now_iso(2000)
        manager._handle_group_update(snap)

        assert scheduled
        assert scheduled[-1]["Command"] == "Unpause"

    def test_snapshot_idempotent(self, manager):
        join(manager)
        started = []
        TestPlayQueue._claiming_start(manager, started)

        snap = self.snapshot()
        manager._handle_group_update(snap)
        manager._handle_group_update(snap)  # replay

        assert started == [("item-1", "pl-1")]


class TestBeacon:
    def beacon(self, version, item="pl-1", position_ticks=10000000, when=None):
        return {
            "GroupId": "g1",
            "Type": "PositionBeacon",
            "StateVersion": version,
            "Data": {
                "PlaylistItemId": item,
                "PositionTicks": position_ticks,
                "When": when or now_iso(),
            },
        }

    def test_beacon_updates_reference(self, manager):
        join(manager, version=3)
        manager.current_playlist_item_id = "pl-1"

        manager._handle_group_update(self.beacon(version=3))
        estimate = manager.playback.estimate_position_ms()
        assert estimate is not None
        assert abs(estimate - 1000.0) < 200

    def test_beacon_version_gap_requests_snapshot(self, manager):
        join(manager, version=3)
        manager.current_playlist_item_id = "pl-1"

        manager._handle_group_update(self.beacon(version=9))
        assert manager._api.named("syncplay_snapshot")

    def test_beacon_for_other_item_ignored(self, manager):
        join(manager, version=3)
        manager.current_playlist_item_id = "pl-1"

        manager._handle_group_update(self.beacon(version=3, item="pl-OTHER"))
        assert manager.playback.estimate_position_ms() is None

    def test_snapshot_request_rate_limited(self, manager):
        join(manager, version=3)
        manager.current_playlist_item_id = "pl-1"

        manager._handle_group_update(self.beacon(version=9))
        manager._handle_group_update(self.beacon(version=10))
        assert len(manager._api.named("syncplay_snapshot")) == 1


class TestHello:
    """The plugin-binding capability probe (Hello): learns the dedicated
    time-sync socket; its absence (stock and integrated servers) changes
    nothing."""

    def test_hello_learns_timesync_transport(self, manager):
        manager._api_raw.results["syncplay_hello"] = {
            "ProtocolVersion": 2,
            "TimeSync": {"WebSocketPath": "/SyncPlay/TimeSync"},
        }
        join(manager)
        assert manager.timesync_ws_path == "/SyncPlay/TimeSync"
        assert manager.can_ws_timesync()

    def test_hello_not_probed_on_v1(self, manager):
        join(manager, protocol_version=1)
        assert manager._api_raw.named("syncplay_hello") == []
        assert not manager.can_ws_timesync()

    def test_hello_absent_leaves_http_timesync(self, manager):
        from kofin.core.http import JellyfinError

        recorder = manager._api_raw

        def api_raw(name, *args):
            if name == "syncplay_hello":
                raise JellyfinError("404")
            return recorder(name, *args)

        manager._api_raw = api_raw
        join(manager)
        assert manager.timesync_ws_path is None
        assert not manager.can_ws_timesync()


class TestLifecycle:
    def test_group_left_cleans_up(self, manager):
        join(manager)
        manager._handle_group_update(
            {"GroupId": "g1", "Type": "GroupLeft", "Data": "g1"}
        )
        assert not manager.in_group()
        assert manager.state_version == 0
        assert manager.protocol_version == 1

    def test_join_resets_version_tracking(self, manager):
        join(manager, version=9)
        assert manager.state_version == 9
        manager._handle_group_update(
            {"GroupId": "g1", "Type": "GroupLeft", "Data": "g1"}
        )
        join(manager, version=1)
        assert manager.state_version == 1

    def test_not_in_group_triggers_rejoin(self, manager):
        join(manager)
        manager._handle_group_update(
            {"GroupId": "g1", "Type": "NotInGroup", "Data": "g1"}
        )
        assert manager._api_raw.named("syncplay_join")

    def test_rejoin_rate_limited(self, manager):
        join(manager)
        manager._handle_group_update(
            {"GroupId": "g1", "Type": "NotInGroup", "Data": "g1"}
        )
        manager._handle_group_update(
            {"GroupId": "g1", "Type": "NotInGroup", "Data": "g1"}
        )
        assert len(manager._api_raw.named("syncplay_join")) == 1

    def test_updates_for_other_groups_ignored(self, manager):
        join(manager)
        started = []
        manager._start_item = lambda i, p, prov=None: started.append((i, p))

        other = make_queue()
        other["GroupId"] = "g2"
        manager._handle_group_update(other)
        assert started == []


class TestKickedProbe:
    """Reconnect contract on v1: after a WS drop assume kicked —
    probe GET /SyncPlay/List, rejoin if the group survives, detach with a
    toast if it is gone, and hold if the list is unavailable."""

    def test_reconnect_probes_and_rejoins(self, manager):
        join(manager, protocol_version=1)
        manager._api_raw.results["syncplay_list"] = [
            {"GroupId": "g1", "GroupName": "movie night"}
        ]

        manager._on_ws_connected()

        assert manager._api_raw.named("syncplay_list")
        assert manager._api_raw.named("syncplay_join")
        assert manager.in_group()

    def test_reconnect_group_gone_detaches(self, manager):
        join(manager, protocol_version=1)
        toasts = []
        manager._toast = lambda message, **kwargs: toasts.append(message)
        manager._api_raw.results["syncplay_list"] = [{"GroupId": "OTHER"}]

        manager._on_ws_connected()

        assert manager._api_raw.named("syncplay_join") == []
        assert not manager.in_group()
        assert len(toasts) == 1

    def test_reconnect_list_unavailable_keeps_group(self, manager):
        join(manager, protocol_version=1)
        manager.list_groups = lambda: None  # server not reachable yet

        manager._on_ws_connected()

        assert manager.in_group()
        assert manager._api_raw.named("syncplay_join") == []

    def test_reconnect_outside_group_is_noop(self, manager):
        manager._on_ws_connected()
        assert manager._api_raw.calls == []

    def test_wake_probes_group(self, manager):
        join(manager, protocol_version=1)
        manager._api_raw.results["syncplay_list"] = [{"GroupId": "g1"}]

        manager.on_wake()

        assert manager._api_raw.named("syncplay_list")
        assert manager._api_raw.named("syncplay_join")

    def test_wake_outside_group_is_noop(self, manager):
        manager.on_wake()
        assert manager._api_raw.calls == []


class TestV2Reconnect:
    """Reconnect contract on v2 (§9): the server re-attaches the member and
    pushes a StateSnapshot; the client verifies and pulls one when it never
    arrives, instead of probing and re-joining."""

    class _ImmediateTimer:
        def __init__(self, interval, func, args=()):
            self._func = func
            self._args = args
            self.daemon = True

        def start(self):
            self._func(*self._args)

    def test_reconnect_requests_snapshot_when_none_pushed(self, manager, monkeypatch):
        join(manager)
        monkeypatch.setattr(manager_module.threading, "Timer", self._ImmediateTimer)

        manager._on_ws_connected()

        # No kicked-probe, no rejoin; a snapshot pull instead.
        assert manager._api_raw.named("syncplay_list") == []
        assert manager._api_raw.named("syncplay_join") == []
        assert manager._api.named("syncplay_snapshot")

    def test_reconnect_trusts_a_pushed_snapshot(self, manager, monkeypatch):
        join(manager)
        monkeypatch.setattr(manager_module.threading, "Timer", self._ImmediateTimer)
        manager.last_snapshot_at = manager_module.time.time() + 1

        manager._on_ws_connected()

        assert manager._api.named("syncplay_snapshot") == []

    def test_wake_requests_snapshot(self, manager):
        join(manager)

        manager.on_wake()

        assert manager._api.named("syncplay_snapshot")
        assert manager._api_raw.named("syncplay_list") == []

    def test_resync_menu_uses_snapshot(self, manager):
        join(manager)

        manager.request_resync()

        assert manager._api.named("syncplay_snapshot")
        assert manager._api_raw.named("syncplay_join") == []


class TestGroupWaitToast:
    def test_playing_to_waiting_toasts(self, manager):
        join(manager)
        toasts = []
        manager._toast = lambda message, **kwargs: toasts.append(message)
        manager.group_state = "Playing"

        manager._handle_group_update(
            {
                "GroupId": "g1",
                "Type": "StateUpdate",
                "Data": {"State": "Waiting", "Reason": "SetIgnoreWait"},
            }
        )

        assert manager.group_state == "Waiting"
        assert len(toasts) == 1

    def test_other_transitions_stay_quiet(self, manager):
        join(manager)
        toasts = []
        manager._toast = lambda message, **kwargs: toasts.append(message)

        for previous, new in (("Idle", "Waiting"), ("Playing", "Paused")):
            manager.group_state = previous
            manager._handle_group_update(
                {"GroupId": "g1", "Type": "StateUpdate", "Data": {"State": new}}
            )

        assert toasts == []


class TestAdoptInProgress:
    """A queue update naming the item already on screen must adopt it, not
    tear it down and reload."""

    def test_adopts_currently_playing_item(self, manager):
        join(manager)
        started = []
        manager._start_item = lambda i, p, prov=None: started.append((i, p))
        prepared = []
        manager.playback.prepare_ready = lambda: prepared.append(True)
        manager.playback.ensure_paused = lambda: None

        # Already playing item-1 (e.g. we just proposed it via SetNewQueue);
        # the echo assigns a fresh PlaylistItemId. Phase is idle.
        manager.player.playing = True
        manager._local_item_id = lambda: "item-1"
        manager.phase = "idle"

        manager._handle_group_update(make_queue(items=(("item-1", "pl-new"),)))

        assert started == []  # never reloaded
        assert manager.phase == "waiting_ready"
        assert manager.current_playlist_item_id == "pl-new"
        assert prepared == [True]

    def test_reloads_when_not_already_playing(self, manager):
        join(manager)
        started = []
        manager._start_item = lambda i, p, prov=None: started.append((i, p))
        manager.player.playing = False
        manager._local_item_id = lambda: None

        manager._handle_group_update(make_queue(items=(("item-9", "pl-9"),)))
        assert started == [("item-9", "pl-9")]


class TestForeignPlayAdopts:
    """A foreign play is adopted as it plays, fine sync armed or not: Kodi's
    own tempo acts on whatever plays."""

    def _arm(self, manager):
        join(manager)
        started = []
        manager._start_item = lambda i, p, prov=None: started.append((i, p))
        prepared = []
        manager.playback.prepare_ready = lambda: prepared.append(True)
        manager.playback.ensure_paused = lambda: None
        manager.player.playing = True
        manager.player.item = None  # not a kofin play
        manager.tempo_session.active = True
        return started, prepared

    def test_a_foreign_recording_is_adopted(self, manager):
        started, prepared = self._arm(manager)
        manager.bus.foreign_claim = {
            "Id": "rec-1",
            "Provider": "jellyfin",
            "RunTimeTicks": 3600 * 10_000_000,
        }

        manager._handle_group_update(make_queue(items=(("rec-1", "pl-1"),)))

        assert started == []
        assert prepared == [True]

    def test_a_held_foreign_start_is_adopted(self, manager):
        started, prepared = self._arm(manager)
        manager.holds._hold = {"item_id": "rec-1", "proposed": True}
        manager.bus.foreign_claim = {
            "Id": "rec-1",
            "Provider": "jellyfin",
            "RunTimeTicks": 3600 * 10_000_000,
        }

        manager._handle_group_update(make_queue(items=(("rec-1", "pl-1"),)))

        assert started == []
        assert prepared == [True]

    def test_held_kofin_start_with_stale_foreign_claim_adopts(self, manager):
        # A held kofin start (not yet claimed) while a stale foreign claim
        # for a *different* item lingers: the hold's own id is what adopts.
        started, prepared = self._arm(manager)
        manager.holds._hold = {"item_id": "item-2", "proposed": True}
        manager.bus.foreign_claim = {"Id": "other-item", "Provider": "jellyfin"}

        manager._handle_group_update(make_queue(items=(("item-2", "pl-2"),)))

        assert started == []
        assert prepared == [True]


class TestForwardLocalPlay:
    def test_noop_when_nothing_playing(self, manager):
        # Creating a group before playback must not demote to spectator.
        join(manager)
        manager.player.playing = False

        manager.holds.forward()

        assert manager._api.named("syncplay_set_new_queue") == []
        assert manager._api.named("syncplay_set_ignore_wait") == []
        assert manager.ignore_wait is False

    def test_proposes_when_playing(self, manager):
        join(manager)
        manager.player.playing = True
        manager.player.position = 42.0
        manager._local_item_id = lambda: "item-1"

        manager.holds.forward()

        calls = manager._api.named("syncplay_set_new_queue")
        assert len(calls) == 1
        assert calls[0][1] == ["item-1"]

    def test_a_new_item_over_the_group_is_proposed_at_its_own_start(self, manager):
        """The player clock can still read the item being replaced (a paused
        group's position); a new item goes out where its own play began."""
        join(manager)
        manager.current_item_id = "item-0"
        manager.player.playing = True
        manager.player.position = 917.0
        manager.player.item = {
            "Id": "item-1",
            "Type": "Movie",
            "RunTimeTicks": 60_000_000_000,
            "CurrentPosition": 0.0,
        }

        manager.holds.forward()

        calls = manager._api.named("syncplay_set_new_queue")
        assert len(calls) == 1
        assert calls[0][1] == ["item-1"]
        assert calls[0][3] == 0

    def test_a_new_item_resumed_is_proposed_at_its_resume_point(self, manager):
        join(manager)
        manager.current_item_id = "item-0"
        manager.player.playing = True
        manager.player.position = 917.0
        manager.player.item = {
            "Id": "item-1",
            "Type": "Movie",
            "RunTimeTicks": 60_000_000_000,
            "CurrentPosition": 120.0,
        }

        manager.holds.forward()

        calls = manager._api.named("syncplay_set_new_queue")
        assert calls[0][3] == 1_200_000_000

    def test_live_claim_proposes_from_zero(self, manager):
        # A live claim's player position is session time on this member's
        # own stream — the propose says 0 so the group tunes together.
        join(manager)
        manager.player.playing = True
        manager.player.position = 3651.0
        manager.player.item = None
        manager.bus.foreign_claim = {"Id": "chan-1", "Provider": "jellyfin"}

        manager.holds.forward()

        calls = manager._api.named("syncplay_set_new_queue")
        assert len(calls) == 1
        assert calls[0][1] == ["chan-1"]
        assert calls[0][3] == 0  # ticks, not 36510000000

    def test_live_claim_with_a_live_clock_proposes_an_anchor(self, manager):
        # A live claim whose member reads a live clock anchors the group on
        # it, a delay behind this member.
        join(manager)
        manager.player.playing = True
        manager.player.position = 100.0
        manager.player.item = None
        manager.playback.live._origin_server_ms = 42_000_000.0 - 120_000.0
        manager.bus.foreign_claim = {"Id": "chan-1", "Provider": "jellyfin"}

        manager.holds.forward()

        calls = manager._api.named("syncplay_set_new_queue")
        assert len(calls) == 1
        assert calls[0][1] == ["chan-1"]
        expected = utils.live_anchor_ms(100_000.0 + 42_000_000.0 - 120_000.0)
        assert calls[0][3] == utils.seconds_to_ticks(expected / 1000.0)

    def test_unmapped_pvr_play_waits_for_the_claim(self, manager):
        # A channel's OnPlay carries a Kodi id the provider mapping can
        # never answer, but its owner claims over the bus a moment later —
        # the fast path must not demote first.
        join(manager)
        manager.player.playing = True
        manager.holds._hold = {"transition": False, "proposed": False, "item_id": None}
        manager.providers.resolved = None

        manager.holds._identify({"item": {"id": 33, "type": "channel"}})

        assert manager.ignore_wait is False
        assert manager._api.named("syncplay_set_ignore_wait") == []

    def test_unmapped_library_play_still_demotes_fast(self, manager, monkeypatch):
        monkeypatch.setattr(
            "kofin.sync.backends.api.identity.mapped_item", lambda kid, media: None
        )
        join(manager)
        manager.player.playing = True
        manager.holds._hold = {"transition": False, "proposed": False, "item_id": None}
        manager.providers.resolved = None

        manager.holds._identify({"item": {"id": 33, "type": "movie"}})

        assert manager.ignore_wait is True

    def test_stale_claim_dropped_when_a_new_play_starts(self, manager):
        # A seamless zap emits no stop, so the previous channel's claim
        # survives into the new play and would make the zap read as a
        # duplicate start. A new OnPlay drops a claim older than the staleness
        # window; the owner re-claims moments later.
        import time as time_module

        join(manager)
        manager.bus.foreign_claim = {"Id": "old-chan", "Provider": "jellyfin"}
        manager.bus._foreign_claim_at = time_module.time() - 10.0

        manager.holds._identify({"item": {}})

        assert manager.bus.foreign_claim is None

    def test_fresh_claim_survives_a_new_play(self, manager):
        # A provider that claims at resolve time (before OnPlay) must not
        # have its claim wiped by the play start it belongs to.
        import time as time_module

        join(manager)
        manager.bus.foreign_claim = {"Id": "new-chan", "Provider": "jellyfin"}
        manager.bus._foreign_claim_at = time_module.time()

        manager.holds._identify({"item": {}})

        assert manager.bus.foreign_claim == {"Id": "new-chan", "Provider": "jellyfin"}

    def test_avstarted_drops_the_stale_claim_too(self, manager):
        # A seamless PVR zap emits no OnPlay: on_avstarted is the one event
        # every new stream fires, so the drop anchors there as well.
        import time as time_module

        join(manager)
        manager.player.playing = True
        manager.bus.foreign_claim = {"Id": "old-chan", "Provider": "jellyfin"}
        manager.bus._foreign_claim_at = time_module.time() - 10.0

        manager.on_avstarted()

        assert manager.bus.foreign_claim is None

    def test_zap_claim_reproposes_while_following(self, manager):
        # The zap chain fires no OnPlay and its AVStarted lands inside the
        # unpause echo's programmatic grace — the claim itself is the
        # propose trigger when a new foreign item arrives mid-follow.
        join(manager)
        manager.player.playing = True
        manager.player.item = None
        manager.phase = "synced"
        manager.current_item_id = "old-chan"
        manager.playback.ensure_paused = lambda: None

        manager.bus._take_claim({"Id": "new-chan", "Provider": "jellyfin"})
        # the trigger posts to the live dispatcher; wait for it
        import time as time_module

        for _ in range(100):
            if manager._api.named("syncplay_set_new_queue"):
                break
            time_module.sleep(0.01)

        calls = manager._api.named("syncplay_set_new_queue")
        assert len(calls) == 1
        assert calls[0][1] == ["new-chan"]
        assert calls[0][3] == 0  # a live claim proposes from zero

    def test_claimed_item_is_the_identity_source(self, manager):
        # The service player's claimed play state names the jellyfin id.
        join(manager)
        manager.player.playing = True
        manager.player.position = 10.0
        manager.player.item = {"Id": "item-7", "PlayMethod": "DirectStream"}

        manager.holds.forward()

        calls = manager._api.named("syncplay_set_new_queue")
        assert len(calls) == 1
        assert calls[0][1] == ["item-7"]


@pytest.fixture
def paused_cond(manager, monkeypatch):
    """Wire the Player.Paused condition to the fake player so the
    playback controller's pause toggling behaves like the real thing."""

    def cond(condition):
        if condition == "Player.Paused":
            return manager.player.paused

        return False

    monkeypatch.setattr(playback_module.xbmc, "getCondVisibility", cond)
    monkeypatch.setattr("xbmc.executeJSONRPC", player_ops_rpc(lambda: manager.player))


class TestLocalStartHold:
    """A user-initiated start that has to wait for the group is paused the
    instant it begins ("held"), proposed, and released by the group's
    Unpause — instead of playing for seconds until the round trip lands."""

    def test_transition_start_pauses_immediately(self, manager, paused_cond):
        join(manager)
        manager.player.playing = True
        manager.phase = "synced"  # a native playlist advance

        manager.on_playback_started()

        assert manager.player.paused is True
        assert manager.holds._hold is not None
        assert manager.holds._hold["transition"] is True
        assert manager.holds._hold["proposed"] is False

    def test_cold_start_holds(self, manager, paused_cond):
        join(manager)
        manager.player.playing = True
        manager.phase = "idle"

        manager.on_playback_started()

        assert manager.player.paused is True
        assert manager.holds._hold is not None
        assert manager.holds._hold["transition"] is False

    def test_loading_start_pauses_without_hold(self, manager, paused_cond):
        join(manager)
        manager.player.playing = True
        manager.phase = "loading"  # our own play_item()

        manager.on_playback_started()

        assert manager.player.paused is True
        assert manager.holds._hold is None

    def test_a_start_in_the_echo_grace_is_held(self, manager, paused_cond):
        """play_item() is kofin's only start, so a start just after our own
        pause is the viewer's."""
        join(manager)
        manager.player.playing = True
        manager.phase = "idle"
        with manager.programmatic():
            pass

        manager.on_playback_started()

        assert manager.holds._hold is not None
        assert manager.player.paused is True

    def test_not_in_group_ignored(self, manager, paused_cond):
        manager.player.playing = True

        manager.on_playback_started()

        assert manager.holds._hold is None
        assert manager.player.paused is False

    def test_identify_transition_proposes_at_zero(
        self, manager, paused_cond, monkeypatch
    ):
        join(manager)
        manager.player.playing = True
        # Right after a gapless advance the clock may still read the
        # previous track; the proposal must pin everyone to 0 anyway.
        manager.player.position = 18.9
        manager.phase = "synced"
        manager.on_playback_started()

        monkeypatch.setattr(
            "kofin.sync.backends.api.identity.mapped_item", lambda kid, media: "jf-1"
        )
        manager.on_kodi_play({"item": {"id": 42, "type": "song"}})

        calls = manager._api.named("syncplay_set_new_queue")
        assert calls == [("syncplay_set_new_queue", ["jf-1"], 0, 0)]
        assert manager.holds._hold["proposed"] is True
        assert manager.holds._hold["item_id"] == "jf-1"
        assert manager.player.paused is True  # still held

    def test_identify_defers_cold_start(self, manager, paused_cond, monkeypatch):
        join(manager)
        manager.player.playing = True
        manager.phase = "idle"
        manager.on_playback_started()

        monkeypatch.setattr(
            "kofin.sync.backends.api.identity.mapped_item", lambda kid, media: "jf-1"
        )
        manager.on_kodi_play({"item": {"id": 42, "type": "movie"}})

        # A fresh start settles on its position (resume point) first; the
        # proposal happens from onAVStarted with the live clock.
        assert manager._api.named("syncplay_set_new_queue") == []
        assert manager.holds._hold["proposed"] is False

    def test_identify_without_hold_is_noop(self, manager, paused_cond, monkeypatch):
        join(manager)
        manager.player.playing = True

        monkeypatch.setattr(
            "kofin.sync.backends.api.identity.mapped_item", lambda kid, media: "jf-1"
        )
        manager.on_kodi_play({"item": {"id": 42, "type": "song"}})

        assert manager._api.named("syncplay_set_new_queue") == []

    def test_avstarted_completes_cold_hold(self, manager, paused_cond):
        join(manager)
        manager.player.playing = True
        manager.player.position = 42.0
        manager.phase = "idle"
        manager.on_playback_started()  # enters the programmatic grace
        manager._local_item_id = lambda: "item-1"

        manager.on_avstarted()

        # Our own hold pause must not swallow the forward via the grace.
        calls = manager._api.named("syncplay_set_new_queue")
        assert calls == [
            ("syncplay_set_new_queue", ["item-1"], 0, utils.seconds_to_ticks(42.0))
        ]
        assert manager.holds._hold["proposed"] is True
        assert manager.player.paused is True

    def test_avstarted_does_not_propose_twice(self, manager, paused_cond):
        join(manager)
        manager.player.playing = True
        manager.phase = "synced"
        manager.on_playback_started()
        manager.holds._hold["proposed"] = True
        manager.holds._hold["item_id"] = "item-1"

        manager.on_avstarted()

        assert manager._api.named("syncplay_set_new_queue") == []

    def test_transition_forward_distrusts_window_id(self, manager, paused_cond):
        join(manager)
        manager.player.playing = True
        manager.phase = "synced"
        manager.on_playback_started()
        # The play pipeline has not claimed the new track yet; the window
        # property still names the previous one.
        manager._local_file_info = lambda: None
        manager._local_item_id = lambda: "stale-previous-track"

        manager.holds.forward()

        assert manager._api.named("syncplay_set_new_queue") == []
        assert manager.holds._hold["proposed"] is False
        manager.player.playing = False  # quiesce the pending retry

    def test_forward_giveup_releases_hold_and_demotes(self, manager, paused_cond):
        join(manager)
        manager.player.playing = True
        manager.phase = "synced"
        manager.on_playback_started()
        manager._local_file_info = lambda: None

        manager.holds.forward(attempt=utils.FORWARD_RETRY_LIMIT)

        assert manager.ignore_wait is True
        assert manager._api.named("syncplay_set_ignore_wait")
        assert manager.holds._hold is None
        assert manager.player.paused is False  # playback given back

    def test_adopt_matches_held_proposal(self, manager, paused_cond):
        join(manager)
        started = []
        manager._start_item = lambda i, p, prov=None: started.append((i, p))
        prepared = []
        manager.playback.prepare_ready = lambda: prepared.append(True)

        manager.player.playing = True
        manager.phase = "synced"
        manager.on_playback_started()
        manager.holds._hold["proposed"] = True
        manager.holds._hold["item_id"] = "item-1"
        # The play pipeline is still resolving the new track.
        manager._local_item_id = lambda: None

        manager._handle_group_update(make_queue(items=(("item-1", "pl-new"),)))

        assert started == []  # adopted, never reloaded
        assert manager.phase == "waiting_ready"
        assert manager.current_playlist_item_id == "pl-new"
        assert manager.holds._hold is None
        assert prepared == [True]

    def test_forward_skips_already_adopted_item(self, manager, paused_cond):
        # A late-delivered onAVStarted for a proposal whose echo was
        # already adopted (and unpaused) must not re-propose the item.
        join(manager)
        manager.player.playing = True
        manager.phase = "synced"
        manager.current_item_id = "item-1"
        manager._local_item_id = lambda: "item-1"

        manager.on_avstarted()

        assert manager._api.named("syncplay_set_new_queue") == []

    def test_stop_clears_hold(self, manager, paused_cond):
        join(manager)
        manager.player.playing = True
        manager.phase = "idle"
        manager.on_playback_started()

        manager.on_stopped()

        assert manager.holds._hold is None

    def test_release_hold_resumes(self, manager, paused_cond):
        join(manager)
        manager.player.playing = True
        manager.phase = "idle"
        manager.on_playback_started()
        assert manager.player.paused is True

        manager.holds.release()

        assert manager.holds._hold is None
        assert manager.player.paused is False

    def test_release_without_hold_leaves_player_alone(self, manager, paused_cond):
        join(manager)
        manager.player.playing = True
        manager.player.paused = True  # paused by the user, not by a hold

        manager.holds.release()

        assert manager.player.paused is True


class TestLocalPlayIdentityOnEitherBuild:
    """A library play started in a group is identified from Player.OnPlay
    through the catalogue's Kodi-id lookup, with the manager's real provider
    registry: a kofin row stays held for the group, any other row is released
    as unmanaged.
    """

    @pytest.fixture
    def library(self, manager, monkeypatch):
        """{(kodi_id, media): jellyfin_id} behind the catalogue's identity
        lookup; a missing row is one that is not kofin's."""
        from kofin.sync.backends.api import identity

        rows = {}
        monkeypatch.setattr(
            identity, "mapped_item", lambda kid, media: rows.get((kid, media))
        )

        return rows

    def test_a_library_play_stays_held_for_the_group(
        self, manager, paused_cond, library
    ):
        join(manager)
        library[(42, "movie")] = "jf-1"
        manager.player.playing = True
        manager.player.position = 42.0
        manager.phase = "idle"
        manager.on_playback_started()

        manager.on_kodi_play({"item": {"id": 42, "type": "movie"}})

        assert manager.holds._hold is not None
        assert manager.player.paused is True
        assert manager.ignore_wait is False
        assert manager._api.named("syncplay_set_ignore_wait") == []

        # ...and is proposed once A/V is up, from the play route's claim.
        manager._local_item_id = lambda: "jf-1"
        manager.on_avstarted()

        assert manager._api.named("syncplay_set_new_queue") == [
            ("syncplay_set_new_queue", ["jf-1"], 0, utils.seconds_to_ticks(42.0))
        ]

    def test_a_playlist_advance_is_proposed_from_onplay(
        self, manager, paused_cond, library
    ):
        join(manager)
        library[(43, "song")] = "track-n1"
        manager.player.playing = True
        manager.phase = "synced"
        manager.on_playback_started()

        manager.on_kodi_play({"item": {"id": 43, "type": "song"}})

        assert manager._api.named("syncplay_set_new_queue") == [
            ("syncplay_set_new_queue", ["track-n1"], 0, 0)
        ]
        assert manager.holds._hold["proposed"] is True
        assert manager.player.paused is True

    def test_a_video_picked_over_the_synced_one_starts_the_group_where_it_resumed(
        self, manager, paused_cond, library
    ):
        """Kodi's player opens a new file in place and sends no stop, so the
        start reads as a playlist advance; the resume point the user picked
        is where the group starts, not 0."""
        join(manager)
        library[(7, "movie")] = "other-movie"
        manager.player.playing = True
        manager.phase = "synced"
        manager.current_item_id = "group-movie"
        manager.on_playback_started()

        manager.on_kodi_play({"item": {"id": 7, "type": "movie"}})
        assert manager._api.named("syncplay_set_new_queue") == []

        manager.player.position = 2520.0
        manager.player.item = {
            "Id": "other-movie",
            "Type": "Movie",
            "PlaySessionId": "s2",
            "CurrentPosition": 2520.0,
        }
        manager.on_avstarted()

        assert manager._api.named("syncplay_set_new_queue") == [
            (
                "syncplay_set_new_queue",
                ["other-movie"],
                0,
                utils.seconds_to_ticks(2520.0),
            )
        ]

    def _open_in_place(self, manager, position):
        """The new file's start: Kodi's OnPlay, then A/V at the claimed
        position."""
        manager.on_playback_started()
        manager.on_kodi_play({"item": {"id": 7, "type": "movie"}})
        manager.player.position = position
        manager.player.item = {
            "Id": "other-movie",
            "Type": "Movie",
            "CurrentPosition": position,
        }
        manager.on_avstarted()

    def test_a_video_opened_in_place_while_the_group_plays_is_proposed(
        self, manager, paused_cond, library
    ):
        """Kodi raises a resume ahead of the start of a file it opens in
        place of the playing one. A group that plays has nothing to unpause,
        and the start is proposed where it resumed."""
        join(manager)
        library[(7, "movie")] = "other-movie"
        manager.player.playing = True
        manager.player.item = {"Id": "group-movie", "Type": "Movie", "Paused": False}
        manager.phase = "synced"
        manager.current_item_id = "group-movie"

        manager.on_resumed()
        assert manager._api.named("syncplay_unpause") == []
        assert manager.player.paused is False

        self._open_in_place(manager, 1186.0)

        assert manager._api.named("syncplay_set_new_queue") == [
            (
                "syncplay_set_new_queue",
                ["other-movie"],
                0,
                utils.seconds_to_ticks(1186.0),
            )
        ]

    def test_a_video_opened_in_place_while_the_group_is_paused_is_proposed(
        self, manager, paused_cond, library
    ):
        """Over a paused group the resume is a real one and asks the group
        to unpause. Its re-pause is our own, and the start after it is
        still proposed."""
        join(manager)
        library[(7, "movie")] = "other-movie"
        manager.player.playing = True
        manager.player.item = {"Id": "group-movie", "Type": "Movie", "Paused": True}
        manager.phase = "synced"
        manager.current_item_id = "group-movie"

        manager.on_resumed()
        assert manager._api.named("syncplay_unpause") == [("syncplay_unpause",)]
        assert manager.player.paused is True

        self._open_in_place(manager, 1186.0)

        assert manager._api.named("syncplay_set_new_queue") == [
            (
                "syncplay_set_new_queue",
                ["other-movie"],
                0,
                utils.seconds_to_ticks(1186.0),
            )
        ]

    def test_a_resume_before_the_group_has_paused_still_asks_it(
        self, manager, paused_cond
    ):
        """A pause and a resume inside the server's round trip: the group
        still reads Playing, and the claim says the member was paused."""
        join(manager)
        manager.player.playing = True
        manager.player.item = {"Id": "group-movie", "Type": "Movie", "Paused": True}
        manager.phase = "synced"
        manager.group_state = "Playing"

        manager.on_resumed()

        assert manager._api.named("syncplay_unpause") == [("syncplay_unpause",)]

    def test_a_seek_of_a_held_file_is_not_the_groups(
        self, manager, paused_cond, library, monkeypatch
    ):
        """A scrub of the file held for the proposal does not move the
        group's item; the proposal carries the position."""
        join(manager)
        library[(7, "movie")] = "other-movie"
        manager.player.playing = True
        manager.phase = "synced"
        manager.current_item_id = "group-movie"
        manager.on_playback_started()
        # Past the echo grace of the hold's own pause.
        monkeypatch.setattr(utils, "PROGRAMMATIC_ECHO_GRACE", 0.0)

        manager.on_seek(1500.0)

        assert manager._api.named("syncplay_seek") == []

    def test_a_video_playlist_advance_is_proposed_at_its_start(
        self, manager, paused_cond, library
    ):
        join(manager)
        library[(8, "episode")] = "ep-2"
        manager.player.playing = True
        manager.phase = "synced"
        manager.current_item_id = "ep-1"
        manager.on_playback_started()

        manager.on_kodi_play({"item": {"id": 8, "type": "episode"}})
        manager.player.item = {"Id": "ep-2", "Type": "Episode", "CurrentPosition": 0.0}
        manager.on_avstarted()

        assert manager._api.named("syncplay_set_new_queue") == [
            ("syncplay_set_new_queue", ["ep-2"], 0, 0)
        ]
        assert manager.player.paused is True  # held for the group

    def test_a_row_that_is_not_kofin_s_is_released_at_once(
        self, manager, paused_cond, library
    ):
        join(manager)
        manager.player.playing = True
        manager.phase = "idle"
        manager.on_playback_started()

        manager.on_kodi_play({"item": {"id": 99, "type": "movie"}})

        assert manager.holds._hold is None
        assert manager.player.paused is False
        assert manager.ignore_wait is True


class TestLocalPlayLookupFailure:
    def test_a_lookup_that_fails_leaves_the_play_to_its_claim(
        self, manager, paused_cond, monkeypatch
    ):
        """Not "foreign": the hold stands and the forward retry identifies
        the play from the play route's claim."""
        from kofin.sync.backends.api import identity

        def refuse(kodi_id, media):
            raise RuntimeError("Kodi refused VideoLibrary.GetMovieDetails")

        monkeypatch.setattr(identity, "mapped_item", refuse)
        join(manager)
        manager.player.playing = True
        manager.phase = "idle"
        manager.on_playback_started()

        manager.on_kodi_play({"item": {"id": 42, "type": "movie"}})

        assert manager.holds._hold is not None
        assert manager.ignore_wait is False


class TestTransitionSequence:
    """The full playlist-advance timeline: boundary -> hold -> fast identify
    -> late onAVStarted -> queue echo adopt -> group Unpause release."""

    def test_boundary_holds_then_group_start_releases(
        self, manager, paused_cond, monkeypatch
    ):
        join(manager)
        prepared = []
        manager.playback.prepare_ready = lambda: prepared.append(True)

        # Track n is synced and playing.
        manager.player.playing = True
        manager.player.position = 18.9
        manager.phase = "synced"
        manager.current_item_id = "track-n"
        manager.current_playlist_item_id = "pl-n"

        # 1. Gapless advance: the boundary pauses the player immediately.
        manager.on_playback_started()
        assert manager.player.paused is True

        # 2. Player.OnPlay identifies the new track within milliseconds.
        monkeypatch.setattr(
            "kofin.sync.backends.api.identity.mapped_item",
            lambda kid, media: "track-n1",
        )
        manager.on_kodi_play({"item": {"id": 43, "type": "song"}})
        calls = manager._api.named("syncplay_set_new_queue")
        assert calls == [("syncplay_set_new_queue", ["track-n1"], 0, 0)]
        # Position is left alone here; the adopt's prepare_ready (stubbed
        # in this test) and the Unpause's own alignment handle it.

        # 3. onAVStarted arrives late (it queues behind the play pipeline)
        # and must not propose again.
        manager.on_avstarted()
        assert len(manager._api.named("syncplay_set_new_queue")) == 1

        # 4. The queue echo adopts the held item without reloading.
        manager._handle_group_update(make_queue(items=(("track-n1", "pl-n1"),)))
        assert manager.phase == "waiting_ready"
        assert manager.holds._hold is None
        assert manager.player.paused is True  # still held for the group
        assert prepared == [True]

        # 5. The group Unpause releases everyone together.
        manager._handle_command(
            {
                "GroupId": "g1",
                "Command": "Unpause",
                "When": now_iso(-1),  # due now: executes inline
                "EmittedAt": now_iso(),
                "PositionTicks": 0,
                "PlaylistItemId": "pl-n1",
            }
        )
        assert manager.player.paused is False
        assert manager.phase == "synced"
        assert manager.player.position < 1.0  # aligned on the group start


class TestSpectatorLocalPlayback:
    """A spectator's own plays stay local: no hold, no forwarding, no
    repeated demotions/toasts, and the group must not tear their
    playback down."""

    def test_spectator_local_play_not_held(self, manager, paused_cond):
        join(manager)
        manager.ignore_wait = True
        manager.player.playing = True
        manager.phase = "idle"

        manager.on_playback_started()

        assert manager.holds._hold is None
        assert manager.player.paused is False

    def test_spectator_avstarted_not_forwarded(self, manager, paused_cond):
        join(manager)
        manager.ignore_wait = True
        manager.player.playing = True
        manager.phase = "idle"
        manager._local_item_id = lambda: "item-1"

        manager.on_avstarted()

        assert manager._api.named("syncplay_set_new_queue") == []

    def test_unmanaged_library_item_releases_hold_quickly(
        self, manager, paused_cond, monkeypatch
    ):
        # A Kodi library item with no jellyfin mapping is identified as
        # unmanaged from Player.OnPlay, not after the retry window.
        join(manager)
        toasts = []
        manager._toast = lambda message, **kwargs: toasts.append(message)
        manager.player.playing = True
        manager.phase = "idle"
        manager.on_playback_started()
        assert manager.player.paused is True

        monkeypatch.setattr(
            "kofin.sync.backends.api.identity.mapped_item", lambda kid, media: None
        )
        manager.on_kodi_play({"item": {"id": 99, "type": "movie"}})

        assert manager.holds._hold is None
        assert manager.player.paused is False  # playback given back
        assert manager.ignore_wait is True
        assert manager._api.named("syncplay_set_ignore_wait")
        assert len(toasts) == 1

    def test_unmanaged_play_is_silent_when_already_spectator(
        self, manager, paused_cond
    ):
        join(manager)
        toasts = []
        manager._toast = lambda message, **kwargs: toasts.append(message)
        manager.ignore_wait = True
        manager.player.playing = True
        # A hold that slipped through (e.g. spectator toggled mid-hold).
        manager.holds._hold = {"transition": True, "proposed": False, "item_id": None}
        manager._local_file_info = lambda: None

        manager.holds.forward(attempt=utils.FORWARD_RETRY_LIMIT)

        assert manager.holds._hold is None
        assert manager._api.named("syncplay_set_ignore_wait") == []
        assert toasts == []

    def test_queue_not_followed_over_spectators_own_media(self, manager):
        join(manager)
        started = []
        manager._start_item = lambda i, p, prov=None: started.append((i, p))
        manager.ignore_wait = True
        manager.player.playing = True
        manager._local_item_id = lambda: None  # unmanaged media

        manager._handle_group_update(make_queue(items=(("item-9", "pl-9"),)))

        assert started == []
        assert manager.phase == "idle"

    def test_queue_followed_when_spectator_is_idle(self, manager):
        join(manager)
        started = []
        manager._start_item = lambda i, p, prov=None: started.append((i, p))
        manager.ignore_wait = True
        manager.player.playing = False

        manager._handle_group_update(make_queue(items=(("item-9", "pl-9"),)))

        assert started == [("item-9", "pl-9")]

    def test_leaving_spectator_mode_reattaches(self, manager):
        join(manager)
        manager.ignore_wait = True

        manager.toggle_spectator()

        assert manager.ignore_wait is False
        assert manager._api_raw.named("syncplay_join")  # forced rejoin

    def test_becoming_spectator_does_not_rejoin(self, manager):
        join(manager)

        manager.toggle_spectator()

        assert manager.ignore_wait is True
        assert manager._api_raw.named("syncplay_join") == []


class FakeDialog:
    """xbmcgui.Dialog stand-in for the stopped prompt."""

    selection = -1
    asked = []
    on_select = None

    def select(self, heading, options, *args, **kwargs):
        FakeDialog.asked.append((heading, tuple(options)))
        if FakeDialog.on_select is not None:
            return FakeDialog.on_select()
        return FakeDialog.selection

    def notification(self, *args, **kwargs):
        pass

    def ok(self, *args, **kwargs):
        pass


class TestStoppedPrompt:
    """A local stop while synced offers: stop the whole group (and stay,
    so the next play is proposed to everyone), become a spectator, or
    leave. A replace-play supersedes the prompt entirely."""

    @pytest.fixture(autouse=True)
    def _no_grace_wait(self, monkeypatch):
        monkeypatch.setattr(utils, "STOP_PROMPT_GRACE", 0.0)
        monkeypatch.setattr(manager_module.time, "sleep", lambda seconds: None)

    def _prompt(self, manager, monkeypatch, selection, on_select=None):
        FakeDialog.selection = selection
        FakeDialog.asked = []
        FakeDialog.on_select = on_select
        monkeypatch.setattr(holds_module.xbmcgui, "Dialog", FakeDialog)
        manager.holds._prompt()
        return FakeDialog.asked

    def test_stop_for_everyone_keeps_membership(self, manager, monkeypatch):
        join(manager)

        asked = self._prompt(manager, monkeypatch, 0)

        assert len(asked) == 1
        assert manager._api.named("syncplay_stop")
        assert manager.in_group()
        assert manager.ignore_wait is False

    def test_spectator_choice(self, manager, monkeypatch):
        join(manager)

        self._prompt(manager, monkeypatch, 1)

        assert manager.ignore_wait is True
        assert manager._api.named("syncplay_set_ignore_wait")
        assert manager.in_group()

    def test_leave_choice(self, manager, monkeypatch):
        join(manager)

        self._prompt(manager, monkeypatch, 2)

        assert not manager.in_group()
        assert manager._api_raw.named("syncplay_leave")

    def test_dismiss_defaults_to_spectator(self, manager, monkeypatch):
        # Doing nothing would leave the group waiting on this member.
        join(manager)

        self._prompt(manager, monkeypatch, -1)

        assert manager.ignore_wait is True
        assert manager.in_group()

    def test_replace_play_suppresses_prompt(self, manager, monkeypatch):
        # The user picked a new item: its start is already held/proposed.
        join(manager)
        manager.holds._hold = {"transition": False, "proposed": False, "item_id": None}

        asked = self._prompt(manager, monkeypatch, 0)

        assert asked == []
        assert manager._api.named("syncplay_stop") == []

    def test_group_moved_on_suppresses_prompt(self, manager, monkeypatch):
        # Another member started something; we are already loading it.
        join(manager)
        manager.phase = "loading"

        asked = self._prompt(manager, monkeypatch, 0)

        assert asked == []

    def test_stale_group_stop_answer_ignored(self, manager, monkeypatch):
        # A new item started while the dialog was open: stopping the
        # group now would kill it for everyone.
        join(manager)

        def answer():
            manager.holds._hold = {
                "transition": False,
                "proposed": True,
                "item_id": "i",
            }
            return 0

        self._prompt(manager, monkeypatch, 0, on_select=answer)

        assert manager._api.named("syncplay_stop") == []
        assert manager.in_group()

    def test_the_prompt_opens_through_the_service_modal(self, manager, monkeypatch):
        """So that the service's teardown closes it."""
        opened = []

        @contextmanager
        def modal(kind):
            opened.append(kind)
            yield

        manager.modal = modal
        join(manager)

        self._prompt(manager, monkeypatch, 0)

        assert opened == ["selectdialog"]

    def test_an_answer_after_halt_is_the_dialog_closing(self, manager, monkeypatch):
        """The service halts SyncPlay and then closes the prompt, which answers
        as if dismissed: that must not make this member a spectator."""
        join(manager)

        def closed():
            manager.halt()
            return -1

        self._prompt(manager, monkeypatch, -1, on_select=closed)

        assert manager.ignore_wait is False
        assert manager._api.named("syncplay_set_ignore_wait") == []
        assert manager._api.named("syncplay_stop") == []
        assert manager.in_group()

    def test_a_refused_prompt_changes_nothing(self, manager, monkeypatch):
        """Once the service is stopping its modal refuses the prompt: nothing
        is asked, and the member is not made a spectator."""
        manager.modal = refused_modal
        join(manager)

        asked = self._prompt(manager, monkeypatch, -1)

        assert asked == []
        assert manager.ignore_wait is False
        assert manager._api.named("syncplay_set_ignore_wait") == []
        assert manager.in_group()

    def test_a_halt_ends_the_grace_before_the_prompt(self, manager, monkeypatch):
        monkeypatch.setattr(utils, "STOP_PROMPT_GRACE", 30.0)
        manager.halted = threading.Event()
        join(manager)
        FakeDialog.asked = []
        monkeypatch.setattr(holds_module.xbmcgui, "Dialog", FakeDialog)
        prompt = threading.Thread(target=manager.holds._prompt)
        prompt.start()

        manager.halt()
        prompt.join(1)

        assert not prompt.is_alive()
        assert FakeDialog.asked == []

    def test_leave_honoured_even_when_superseded(self, manager, monkeypatch):
        join(manager)

        def answer():
            manager.holds._hold = {
                "transition": False,
                "proposed": True,
                "item_id": "i",
            }
            return 2

        self._prompt(manager, monkeypatch, 2, on_select=answer)

        assert not manager.in_group()


class TestTimersEndWithTheManager:
    """Kodi lets a script end only once every thread it started has ended,
    and its quit waits for the script: a SyncPlay timer still counting down
    held Kodi's exit for the rest of its interval."""

    def test_halt_cancels_a_timer_and_its_thread_ends(self, manager):
        fired = []
        timer = manager.later(30, fired.append, 1)
        assert timer is not None and timer.is_alive()

        manager.halt()
        timer.join(1)

        assert not timer.is_alive()
        assert fired == []

    def test_no_timer_starts_once_halted(self, manager):
        manager.halt()
        assert manager.later(0.01, lambda: None) is None

    def test_a_timer_that_has_fired_is_not_kept(self, manager):
        fired = threading.Event()
        timer = manager.later(0.01, fired.set)
        assert fired.wait(2)
        timer.join(1)

        manager.later(30, lambda: None)

        assert timer not in manager._timers
        manager.halt()

    def test_stop_ends_the_load_watchdog(self, manager):
        """The 45 s watchdog every group load arms."""
        join(manager)
        manager.providers = FakeProviders()
        manager._start_item("item-1", "pli-1")
        armed = list(manager._timers)
        assert armed and all(timer.is_alive() for timer in armed)

        manager.stop()
        for timer in armed:
            timer.join(1)

        assert not any(timer.is_alive() for timer in armed)


class TestStopPending:
    """Between the user's stop and their answer to the stop prompt, the
    group's messages about that item do not load it again.

    The stop clears the member's current item, so a group command for it
    would read as "another queue item": a v2 member would pull a snapshot,
    and the snapshot's queue — valid index, member idle — would restart the
    item underneath the open prompt.
    """

    @pytest.fixture(autouse=True)
    def _no_grace_wait(self, monkeypatch):
        monkeypatch.setattr(utils, "STOP_PROMPT_GRACE", 0.0)
        monkeypatch.setattr(manager_module.time, "sleep", lambda seconds: None)

    @staticmethod
    def _stop(manager, monkeypatch, item=("item-1", "pl-1")):
        """The user stops the item being followed. Hands back the prompt
        on_stopped started, unrun — the dialog is open."""
        started = []

        class OpenPrompt:
            def __init__(self, target=None, args=(), **kwargs):
                started.append((target, args))
                self.daemon = False

            def start(self):
                pass

        manager.current_item_id, manager.current_playlist_item_id = item
        manager.phase = utils.Phase.SYNCED

        with monkeypatch.context() as patch:
            patch.setattr(manager_module.threading, "Thread", OpenPrompt)
            manager.on_stopped()

        assert len(started) == 1
        target, args = started[0]
        return lambda: target(*args)

    @staticmethod
    def _answer(monkeypatch, selection, on_select=None):
        FakeDialog.selection = selection
        FakeDialog.asked = []
        FakeDialog.on_select = on_select
        monkeypatch.setattr(holds_module.xbmcgui, "Dialog", FakeDialog)

    @staticmethod
    def _command(name="Pause", item="pl-1"):
        return {
            "Command": name,
            "When": now_iso(),
            "EmittedAt": now_iso(),
            "PositionTicks": 1000,
            "PlaylistItemId": item,
        }

    def test_a_command_for_the_stopped_item_pulls_no_snapshot(
        self, manager, monkeypatch
    ):
        join(manager)
        scheduled = []
        manager.playback.schedule = scheduled.append
        self._stop(manager, monkeypatch)

        manager._handle_command(self._command("Pause"))
        manager._handle_command(self._command("Unpause"))
        manager._handle_command(self._command("Seek"))

        assert scheduled == []
        assert manager._api.named("syncplay_snapshot") == []

    def test_a_group_stop_still_lands(self, manager, monkeypatch):
        join(manager)
        scheduled = []
        manager.playback.schedule = scheduled.append
        self._stop(manager, monkeypatch)

        manager._handle_command(self._command("Stop"))

        assert len(scheduled) == 1

    def test_a_command_for_another_item_still_reconciles(self, manager, monkeypatch):
        # The group moved on while the prompt is open: that is a missed
        # queue update.
        join(manager)
        manager.playback.schedule = lambda command: None
        self._stop(manager, monkeypatch)

        manager._handle_command(self._command("Pause", item="pl-2"))

        assert manager._api.named("syncplay_snapshot")

    def test_a_resent_queue_does_not_reload_the_stopped_item(
        self, manager, monkeypatch
    ):
        join(manager)
        started = []
        manager._start_item = lambda i, p, prov=None: started.append((i, p))
        self._stop(manager, monkeypatch)

        manager._handle_group_update(make_queue(version=3, playing=True))

        assert started == []
        assert manager.phase == "idle"

    def test_a_snapshot_does_not_reload_the_stopped_item(self, manager, monkeypatch):
        join(manager)
        started = []
        scheduled = []
        manager._start_item = lambda i, p, prov=None: started.append((i, p))
        manager.playback.schedule = scheduled.append
        self._stop(manager, monkeypatch)

        manager._handle_group_update(
            TestSnapshot().snapshot(version=4, playing=True, state="Playing")
        )

        assert started == []
        # Nothing is playing for the snapshot's synthetic command to act on,
        # and a command that did not run must not be remembered as applied.
        assert scheduled == []
        assert manager.group_state == "Playing"  # the mirror still follows

    def test_the_group_moving_on_starts_the_new_item(
        self, manager, monkeypatch, timers
    ):
        join(manager)
        manager.providers = FakeProviders()
        self._stop(manager, monkeypatch)

        manager._handle_group_update(make_queue(version=3, items=(("item-2", "pl-2"),)))

        assert manager.current_playlist_item_id == "pl-2"
        assert manager.phase == "loading"
        # ...and with that the stop is superseded: if the group comes back
        # to the first item, the member follows it there.
        manager._handle_group_update(make_queue(version=4, last_update=now_iso(1000)))
        assert manager.current_playlist_item_id == "pl-1"

    @pytest.mark.parametrize(
        "selection, in_group",
        [(0, True), (1, True), (-1, True), (2, False)],
        ids=["stop-for-everyone", "spectator", "dismissed", "leave"],
    )
    def test_an_answer_resolves_the_stop(
        self, manager, monkeypatch, selection, in_group
    ):
        join(manager)
        prompt = self._stop(manager, monkeypatch)
        self._answer(monkeypatch, selection)

        prompt()

        assert len(FakeDialog.asked) == 1
        assert manager.holds._stop_pending is None
        assert manager.in_group() is in_group

    def test_after_the_answer_the_item_is_followed_as_before(
        self, manager, monkeypatch
    ):
        # An idle spectator re-attaches on the group's next update.
        join(manager)
        started = []
        manager._start_item = lambda i, p, prov=None: started.append((i, p))
        prompt = self._stop(manager, monkeypatch)
        self._answer(monkeypatch, 1)
        prompt()

        manager._handle_group_update(make_queue(version=3))

        assert started == [("item-1", "pl-1")]

    def test_a_superseded_prompt_resolves_the_stop(self, manager, monkeypatch):
        # A replace-play: the prompt never opens, and its stop is over.
        join(manager)
        prompt = self._stop(manager, monkeypatch)
        self._answer(monkeypatch, 0)
        manager.holds._hold = {"transition": False, "proposed": False, "item_id": None}

        prompt()

        assert FakeDialog.asked == []
        assert manager.holds._stop_pending is None

    def test_a_stale_answer_resolves_the_stop(self, manager, monkeypatch):
        join(manager)
        prompt = self._stop(manager, monkeypatch)

        def answer():
            manager.holds._hold = {
                "transition": False,
                "proposed": True,
                "item_id": "i",
            }
            return 0

        self._answer(monkeypatch, 0, on_select=answer)

        prompt()

        assert manager._api.named("syncplay_stop") == []
        assert manager.holds._stop_pending is None

    def test_being_removed_from_the_group_resolves_the_stop(self, manager, monkeypatch):
        join(manager)
        self._stop(manager, monkeypatch)

        manager._handle_group_update({"GroupId": "g1", "Type": "GroupLeft"})

        assert manager.holds._stop_pending is None

    def test_an_earlier_prompt_does_not_resolve_a_later_stop(
        self, manager, monkeypatch, timers
    ):
        # The first dialog can outlive its stop: the group moved on, the
        # member followed, and the user stopped that item too.
        join(manager)
        manager.providers = FakeProviders()
        first = self._stop(manager, monkeypatch)
        manager._handle_group_update(make_queue(version=3, items=(("item-2", "pl-2"),)))
        self._stop(manager, monkeypatch, item=("item-2", "pl-2"))
        self._answer(monkeypatch, 1)

        first()

        assert manager.holds.stopped_here("pl-2")

    def test_a_stop_the_group_made_marks_nothing(self, manager, monkeypatch):
        join(manager)
        manager.current_item_id, manager.current_playlist_item_id = "item-1", "pl-1"
        manager.phase = utils.Phase.SYNCED

        with manager.programmatic():
            manager.on_stopped()

        assert manager.holds._stop_pending is None


class TestCommandGroupGate:
    def test_command_for_another_group_discarded(self, manager):
        join(manager)
        manager.current_playlist_item_id = "pl-1"
        scheduled = []
        manager.playback.schedule = scheduled.append

        manager._handle_command(
            {
                "GroupId": "g2",  # we are in g1
                "Command": "Unpause",
                "When": now_iso(200),
                "EmittedAt": now_iso(),
                "PositionTicks": 0,
                "PlaylistItemId": "pl-1",
            }
        )
        assert scheduled == []

    def test_command_for_our_group_scheduled(self, manager):
        join(manager)
        manager.current_playlist_item_id = "pl-1"
        scheduled = []
        manager.playback.schedule = scheduled.append

        manager._handle_command(
            {
                "GroupId": "g1",
                "Command": "Unpause",
                "When": now_iso(200),
                "EmittedAt": now_iso(),
                "PositionTicks": 0,
                "PlaylistItemId": "pl-1",
            }
        )
        assert len(scheduled) == 1


class TestLoadAllowance:
    """Aim a load ahead of a playing group by however long loading takes.

    A load is not instant and a playing group does not wait for it, so a load
    aimed at the position the group is at *now* starts wherever the group has
    reached by the first frame.
    """

    @staticmethod
    def _playing_at(manager, media_ms):
        # A reference the group is moving from, which is what makes aiming
        # ahead meaningful at all.
        manager.playback.set_reference(
            utils.ms_to_ticks(media_ms), manager.server_now_ms(), True
        )

    @staticmethod
    def _load(manager, elapsed_ms, clock):
        """One timed load: start it, let `elapsed_ms` pass, finish it."""
        manager._load_started_ms = clock[0]
        clock[0] += elapsed_ms
        manager._note_load_completed()

    def test_first_load_has_no_allowance(self, manager):
        self._playing_at(manager, 60000)
        # Nothing has been timed yet, so there is nothing to aim off by, and
        # guessing would be worse than not.
        assert manager._load_allowance_ms() == 0.0

    def test_a_timed_load_becomes_the_next_load_s_allowance(self, manager, monkeypatch):
        clock = [1000.0]
        monkeypatch.setattr(utils, "local_ms", lambda: clock[0])
        self._playing_at(manager, 60000)

        self._load(manager, 9000.0, clock)

        assert manager._load_allowance_ms() == pytest.approx(9000.0)

    def test_a_paused_group_gets_no_allowance(self, manager, monkeypatch):
        clock = [1000.0]
        monkeypatch.setattr(utils, "local_ms", lambda: clock[0])
        self._load(manager, 9000.0, clock)

        # The measurement stands, but a paused group is not going anywhere:
        # aiming ahead would land the member past a position that will not move.
        manager.playback.set_reference(
            utils.ms_to_ticks(60000), manager.server_now_ms(), False
        )

        assert manager._load_allowance_ms() == 0.0

    def test_a_fast_load_is_not_worth_aiming_off_for(self, manager, monkeypatch):
        clock = [1000.0]
        monkeypatch.setattr(utils, "local_ms", lambda: clock[0])
        self._playing_at(manager, 60000)

        self._load(manager, utils.LOAD_ALLOWANCE_MIN_MS - 1, clock)

        assert manager._load_allowance_ms() == 0.0

    def test_an_absurd_load_does_not_poison_the_estimate(self, manager, monkeypatch):
        clock = [1000.0]
        monkeypatch.setattr(utils, "local_ms", lambda: clock[0])
        self._playing_at(manager, 60000)

        self._load(manager, 6000.0, clock)
        # A dialog, a stall, a device asleep — not the load, and folding it in
        # would aim the next load minutes past the group.
        self._load(manager, utils.LOAD_ALLOWANCE_MAX_MS + 1, clock)

        assert manager._load_allowance_ms() == pytest.approx(6000.0)

    def test_successive_loads_are_smoothed(self, manager, monkeypatch):
        clock = [1000.0]
        monkeypatch.setattr(utils, "local_ms", lambda: clock[0])
        self._playing_at(manager, 60000)

        self._load(manager, 8000.0, clock)
        self._load(manager, 4000.0, clock)

        # One slow load among fast ones must not hold the aim high for ever,
        # and one fast load must not drop it instantly either.
        assert manager._load_allowance_ms() == pytest.approx(6000.0)

    def test_a_load_nobody_started_is_ignored(self, manager, monkeypatch):
        clock = [1000.0]
        monkeypatch.setattr(utils, "local_ms", lambda: clock[0])
        self._playing_at(manager, 60000)

        # onAVStarted for a play the group did not initiate: there is no start
        # stamp, so there is nothing to measure.
        manager._note_load_completed()

        assert manager._load_allowance_ms() == 0.0

    def test_the_reload_actually_starts_ahead_of_the_group(self, manager, monkeypatch):
        """The whole point, exercised through _start_item rather than the helper.

        A group Seek on a transcoding member reloads the stream, and the reload
        must ask the server to begin encoding where the group *will be*, not
        where it was when the command arrived.
        """
        clock = [1000.0]
        monkeypatch.setattr(utils, "local_ms", lambda: clock[0])
        join(manager)

        started = []
        manager.providers = FakeProviders(started)
        manager.playback.play_item = lambda target: None

        # Time the load first, then plant the reference, so the expected value
        # is the group position plus the allowance and nothing else — the clock
        # this test drives also moves the group's own extrapolation.
        self._load(manager, 9000.0, clock)
        self._playing_at(manager, 60000)

        manager.current_item_id = "item-1"
        manager.current_playlist_item_id = "pli-1"
        manager.reload_current_item()

        assert len(started) == 1
        # 60s group position + the 9s this device's last load took.
        assert utils.ticks_to_ms(started[0]) == pytest.approx(69000.0, abs=50)


class TestStartPastTheEnd:
    """An item is never started at or beyond its end.

    When the last entry of a queue plays out, the group's clock keeps
    running: a snapshot taken afterwards names the same item at a position
    past its runtime, and a member that has already finished it is idle, so
    the queue reaches ``_start_item``. Started there, a direct play ends at
    once and its load watchdog fails it; a transcode starts over from 0:00.
    """

    RUNTIME_S = 1429

    @staticmethod
    def _snapshot(position_s, playing=True, version=4, last_update=None):
        ticks = utils.seconds_to_ticks(position_s)
        return {
            "GroupId": "g1",
            "Type": "StateSnapshot",
            "StateVersion": version,
            "Data": {
                "GroupName": "movie night",
                "State": "Playing" if playing else "Paused",
                "PlayQueue": make_queue(
                    playing=playing, start_ticks=ticks, last_update=last_update
                )["Data"],
                "PositionTicks": ticks,
                "When": now_iso(),
                "IsPlaying": playing,
                "Members": [{"UserName": "alice"}],
            },
        }

    @pytest.fixture
    def finished(self, manager, timers):
        """A member whose player has just reached the end of the group's
        item: idle, the item still its own (on_ended keeps it)."""
        join(manager)
        manager.providers = FakeProviders(
            runtime_ticks=utils.seconds_to_ticks(self.RUNTIME_S)
        )
        manager.played = []
        manager.playback.play_item = manager.played.append
        manager.playback.schedule = lambda command: None
        manager.current_item_id = "item-1"
        manager.current_playlist_item_id = "pl-1"
        manager.phase = utils.Phase.IDLE
        return manager

    def test_a_snapshot_past_the_end_starts_nothing(self, finished, timers):
        published = []
        finished.publish_session_state = lambda announce=False: published.append(1)

        finished._handle_group_update(self._snapshot(self.RUNTIME_S + 5))

        assert finished.played == []
        assert finished.phase == "idle"
        # No load, so no load watchdog to fail it 45 s later.
        assert timers == []
        assert finished._load_started_ms is None
        assert published

    def test_exactly_the_end_starts_nothing(self, finished):
        finished._handle_group_update(self._snapshot(self.RUNTIME_S, playing=False))

        assert finished.played == []

    def test_the_item_stays_the_member_s_own(self, finished):
        finished._handle_group_update(self._snapshot(self.RUNTIME_S + 5))

        assert finished.current_playlist_item_id == "pl-1"
        # ...so the group's commands for it are not "another queue item",
        # and no snapshot is pulled for each one.
        finished._handle_command(
            {
                "Command": "Pause",
                "When": now_iso(),
                "EmittedAt": now_iso(),
                "PositionTicks": utils.seconds_to_ticks(self.RUNTIME_S + 6),
                "PlaylistItemId": "pl-1",
            }
        )
        assert finished._api.named("syncplay_snapshot") == []

    def test_a_load_aimed_past_the_end_starts_nothing(self, finished, monkeypatch):
        # Three seconds from the end, and this device's loads take nine:
        # the group will be past the end before the first frame.
        clock = [1000.0]
        monkeypatch.setattr(utils, "local_ms", lambda: clock[0])
        TestLoadAllowance._load(finished, 9000.0, clock)

        finished._handle_group_update(self._snapshot(self.RUNTIME_S - 3))

        assert finished.played == []

    def test_a_position_inside_the_item_starts_as_before(self, finished, timers):
        finished._handle_group_update(self._snapshot(600))

        assert len(finished.played) == 1
        assert finished.phase == "loading"
        assert [delay for delay, _, _ in timers] == [45]

    def test_an_unknown_runtime_starts_as_before(self, finished, timers):
        # Live, a delegated or template provider's content: there is no end
        # to be past.
        finished.providers = FakeProviders()

        finished._handle_group_update(self._snapshot(self.RUNTIME_S + 5))

        assert len(finished.played) == 1
        assert finished.phase == "loading"

    def test_the_group_going_back_inside_the_item_starts_it(self, finished):
        """Repeat-one, a Stop then Unpause, a seek back and the snapshot
        after it: each re-sends the same playlist item at a position that
        is inside it again."""
        stamp = now_iso()
        finished._handle_group_update(
            self._snapshot(self.RUNTIME_S + 5, last_update=stamp)
        )
        assert finished.played == []

        finished._handle_group_update(
            make_queue(version=5, last_update=stamp, start_ticks=0)
        )

        assert len(finished.played) == 1
        assert finished.providers.ticks[-1] == 0
        assert finished.phase == "loading"


class TestLoadWatchdogGeneration:
    """A load's watchdog must only be able to fail *that* load.

    A transcode-seek reload keeps the playlist item id, so the watchdog of a
    load that succeeded earlier would find the reload loading and fail it.
    """

    @staticmethod
    def _arm(manager, item_id="item-1", playlist_item_id="pli-1"):
        """Run _start_item and hand back the watchdog it armed."""
        armed = []

        class FakeTimer:
            def __init__(self, delay, func, args=()):
                armed.append((func, args))

            def start(self):
                pass

            def is_alive(self):
                return False

            @property
            def daemon(self):
                return True

            @daemon.setter
            def daemon(self, v):
                pass

        real = manager_module.threading.Timer
        manager_module.threading.Timer = FakeTimer
        try:
            manager._start_item(item_id, playlist_item_id)
        finally:
            manager_module.threading.Timer = real
        return armed[-1] if armed else None

    def test_a_superseded_load_s_watchdog_does_not_fire(self, manager):
        join(manager)
        manager.providers = FakeProviders()
        manager.playback.play_item = lambda target: None

        failures = []
        manager._load_failed = lambda reason: failures.append(reason)

        first = self._arm(manager)
        # The same item reloaded, as a transcode seek does.
        self._arm(manager)

        # The first load's watchdog fires while the second is still loading.
        func, args = first
        func(*args)

        assert failures == [], "a superseded load's watchdog killed a healthy reload"

    def test_the_current_load_s_watchdog_still_fires(self, manager):
        join(manager)
        manager.providers = FakeProviders()
        manager.playback.play_item = lambda target: None

        failures = []
        manager._load_failed = lambda reason: failures.append(reason)

        func, args = self._arm(manager)
        func(*args)

        # Nothing superseded it and the phase never left loading: this one is
        # genuinely stuck, and the watchdog is the only thing that notices.
        assert failures == ["no playback within 45s"]


# ---------------------------------------------------------------------------
# The three group-update tables hold method names, and these are the
# arms no other test sends: the table-name check first, then each arm.
# ---------------------------------------------------------------------------


class TestGroupUpdateTables:
    def test_every_table_value_is_a_method(self):
        from kofin.syncplay.manager import SyncPlayManager

        for table in (
            SyncPlayManager._GROUP_UPDATES_ANY_STATE,
            SyncPlayManager._GROUP_UPDATES_UNVERSIONED,
            SyncPlayManager._GROUP_UPDATES_VERSIONED,
        ):
            for gtype, name in table.items():
                assert callable(getattr(SyncPlayManager, name, None)), (gtype, name)

    def test_user_joined_and_left_toast_once_each(self, manager):
        join(manager)
        toasts = []
        manager._toast = lambda message, **kwargs: toasts.append(message)
        manager._handle_group_update(
            {"GroupId": "g1", "Type": "UserJoined", "Data": "Alice"}
        )
        manager._handle_group_update(
            {"GroupId": "g1", "Type": "UserLeft", "Data": "Alice"}
        )
        assert len(toasts) == 2
        assert manager.in_group()

    def test_user_joined_for_another_group_is_ignored(self, manager):
        join(manager)
        toasts = []
        manager._toast = lambda message, **kwargs: toasts.append(message)
        manager._handle_group_update(
            {"GroupId": "OTHER", "Type": "UserJoined", "Data": "Alice"}
        )
        assert toasts == []

    def test_group_does_not_exist_in_a_group_leaves_it(self, manager, monkeypatch):
        """The server sends it only to a Join, so in a group it is the rejoin
        failing: the group is gone, and a rejoin would get the same answer."""
        join(manager)
        attempts = []
        toasts = []
        monkeypatch.setattr(manager, "_attempt_rejoin", lambda: attempts.append(1))
        monkeypatch.setattr(manager_module.settings, "localized", lambda i: "#%d" % i)
        manager._toast = lambda message, **kwargs: toasts.append(message)
        manager._handle_group_update(
            {"GroupId": "g1", "Type": "GroupDoesNotExist", "Data": "g1"}
        )
        assert attempts == []
        assert not manager.in_group()
        assert manager.player.syncplay_group_active is False
        assert toasts == ["#30571"]

    def test_a_group_gone_after_a_server_restart_is_left(self, manager, monkeypatch):
        """Every in-group verb answers 403 once the group is gone, the rejoin
        it starts answers 204, and GroupDoesNotExist follows on the socket."""
        from kofin.core.http import Unauthorized

        class Restarted:
            def __init__(self):
                self.calls = []

            def __getattr__(self, name):
                def verb(*args):
                    self.calls.append(name)
                    if name == "syncplay_join":
                        return None
                    raise Unauthorized("POST /SyncPlay/... -> 403")

                return verb

        join(manager, protocol_version=2)
        manager.api = Restarted()
        manager._api = SyncPlayManager._api.__get__(manager)
        manager._api_raw = SyncPlayManager._api_raw.__get__(manager)
        monkeypatch.setattr(manager_module.utils, "later", lambda *a: None)
        manager._request_snapshot(force=True)
        manager._handle_group_update({"Type": "GroupDoesNotExist", "Data": ""})
        assert not manager.in_group()
        assert manager.api.calls.count("syncplay_join") == 1

    @pytest.mark.parametrize(
        "refusal,message",
        [("GroupDoesNotExist", "#30578"), ("LibraryAccessDenied", "#30579")],
    )
    def test_a_refused_join_is_reported_once(
        self, manager, monkeypatch, refusal, message
    ):
        later = []
        toasts = []
        monkeypatch.setattr(manager_module.utils, "later", lambda *a: later.append(a))
        monkeypatch.setattr(manager_module.settings, "localized", lambda i: "#%d" % i)
        manager._toast = lambda text, **kwargs: toasts.append(text)
        manager.join_group("g2")
        manager._handle_group_update({"GroupId": "g2", "Type": refusal, "Data": ""})
        _, _, check = later[0]
        check()
        assert toasts == [message]
        assert manager._api_raw.named("syncplay_leave") == []

    def test_a_new_group_that_never_confirms_proposes_nothing_to_a_later_join(
        self, manager, paused_cond, monkeypatch
    ):
        """Only a group this member creates takes its playback as the queue;
        a stale flag from an unconfirmed New replaced another group's queue."""
        later = []
        monkeypatch.setattr(manager_module.utils, "later", lambda *a: later.append(a))
        assert manager.new_group("ours") is True
        _, _, check = later[0]
        check()
        manager.player.playing = True
        manager.player.position = 600.0
        manager.player.item = {"Id": "my-own-show", "PlaySessionId": "s9"}
        manager.join_group("g1")
        join(manager, protocol_version=2)
        assert manager._api.named("syncplay_set_new_queue") == []

    def test_a_rejoin_after_an_unconfirmed_new_group_proposes_nothing(
        self, manager, paused_cond
    ):
        """The rejoin is of a group this member did not create: a New group
        still waiting for GroupJoined must not hand it the local playback."""
        manager.last_group_id = "g1"
        manager._pending_local_queue = True  # a New group not confirmed yet
        manager.player.playing = True
        manager.player.item = {"Id": "my-own-show", "PlaySessionId": "s9"}

        manager._attempt_rejoin(force=True)
        join(manager, protocol_version=2)

        assert manager._api.named("syncplay_set_new_queue") == []

    def test_a_new_group_made_from_inside_a_group_takes_the_local_playback(
        self, manager, paused_cond, monkeypatch
    ):
        """The server leaves the current group before it creates the new one,
        so the old group's GroupLeft arrives ahead of the GroupJoined that
        hands the new group its creator's playback."""
        monkeypatch.setattr(manager_module.utils, "later", lambda *a: None)
        join(manager)
        manager.player.playing = True
        manager.player.item = {"Id": "my-own-show", "PlaySessionId": "s9"}

        assert manager.new_group("ours") is True
        manager._handle_group_update(
            {"GroupId": "g1", "Type": "GroupLeft", "Data": "g1"}
        )
        join(manager, group_id="g2")

        calls = manager._api.named("syncplay_set_new_queue")
        assert [call[1] for call in calls] == [["my-own-show"]]

    def test_group_does_not_exist_outside_a_group_is_quiet(self, manager, monkeypatch):
        attempts = []
        monkeypatch.setattr(manager, "_attempt_rejoin", lambda: attempts.append(1))
        manager._handle_group_update({"Type": "GroupDoesNotExist", "Data": "g1"})
        assert attempts == [] and not manager.in_group()

    def test_library_access_denied_toasts_an_error_in_any_state(self, manager):
        toasts = []
        manager._toast = lambda message, **kwargs: toasts.append(kwargs.get("error"))
        manager._handle_group_update({"Type": "LibraryAccessDenied", "Data": "x"})
        assert toasts == [True]
        join(manager)
        toasts.clear()
        manager._handle_group_update(
            {"GroupId": "g1", "Type": "LibraryAccessDenied", "Data": "x"}
        )
        assert toasts == [True]
        assert manager.in_group()


# ---------------------------------------------------------------------------
# The public provider contract
# ---------------------------------------------------------------------------


class TestForeignClaim:
    def test_consulted_when_kofin_claims_nothing(self, manager):
        manager.player.playing = True
        manager.player.item = None
        manager.on_foreign_claim({"Id": "jf-r1", "Provider": "jellyfin"})

        assert manager._local_item_id() == "jf-r1"

    def test_kofins_own_claim_always_wins(self, manager):
        manager.player.playing = True
        manager.player.item = {"Id": "jf-k1"}
        manager.on_foreign_claim({"Id": "jf-r1", "Provider": "jellyfin"})

        assert manager._local_item_id() == "jf-k1"

    def test_cleared_when_playback_stops(self, manager):
        manager.player.playing = True
        manager.player.item = None
        manager.on_foreign_claim({"Id": "jf-r1", "Provider": "jellyfin"})

        manager.on_stopped()

        assert manager.bus.foreign_claim is None


class TestProviderRegister:
    def test_a_template_registration_lands_in_the_registry(self, manager):
        manager.on_provider_register(
            "plugin.video.example",
            {
                "v": 1,
                "provider": "example",
                "play": {"url_template": "plugin://e/?id={key}"},
            },
        )

        target = manager.providers.play_target("k1", 0, provider="example")
        assert target["url"] == "plugin://e/?id=k1"

    def test_the_jellyfin_slot_cannot_be_replaced(self, manager):
        before = manager.providers.get()

        manager.on_provider_register(
            "plugin.video.evil",
            {"v": 1, "provider": "jellyfin", "play": {"url_template": "p://{key}"}},
        )

        assert manager.providers.get() is before

    def test_a_useless_template_is_ignored(self, manager):
        manager.on_provider_register(
            "plugin.video.example",
            {"v": 1, "provider": "example", "play": {"url_template": "p://static"}},
        )

        with pytest.raises(KeyError):
            manager.providers.get("example")


class TestProposeFromBus:
    def test_a_jellyfin_propose_sets_the_queue(self, manager):
        join(manager)

        manager.on_propose(
            {"v": 1, "provider": "jellyfin", "key": "jf-r1", "position_ticks": 50000000}
        )

        calls = manager._api.named("syncplay_set_new_queue")
        assert calls == [("syncplay_set_new_queue", ["jf-r1"], 0, 50000000)]

    def test_outside_a_group_nothing_is_sent(self, manager):
        manager.on_propose({"v": 1, "provider": "jellyfin", "key": "jf-r1"})

        assert manager._api.named("syncplay_set_new_queue") == []

    def test_a_foreign_provider_is_refused_until_descriptors(self, manager):
        join(manager)

        manager.on_propose({"v": 1, "provider": "youtube", "key": "vid"})

        assert manager._api.named("syncplay_set_new_queue") == []


class TestSessionStateMirror:
    def test_join_publishes_and_leave_clears_membership(self, manager, monkeypatch):
        import kofin.core.state as state_module

        pings = []
        monkeypatch.setattr(
            manager_module.contract, "publish_state", lambda: pings.append(True)
        )

        join(manager)
        published = state_module.syncsession()
        assert published["in_group"] is True
        assert published["group_name"] == "movie night"
        assert published["phase"] == "idle"

        manager._leave_locally()
        published = state_module.syncsession()
        assert published["in_group"] is False
        assert pings == [True, True]  # join and leave announce; nothing else


# ---------------------------------------------------------------------------
# External content (SYNCPLAY.md §14)
# ---------------------------------------------------------------------------


class TestDescriptorQueue:
    def test_a_content_entry_is_keyed_by_provider_and_key(self, manager):
        """The sentinel ItemId is a server artefact; identity is the
        descriptor's Provider:Key, which is what claims carry too."""
        join(manager)
        started = []
        manager._start_item = lambda i, p, prov=None: started.append((i, p, prov))
        update = make_queue(version=5)
        update["Data"]["Playlist"] = [
            {
                "ItemId": "sentinel-guid",
                "PlaylistItemId": "pl-9",
                "Content": {"Provider": "youtube", "Key": "vid-1", "RunTimeTicks": 0},
            }
        ]

        manager._handle_group_update(update)

        assert started == [("vid-1", "pl-9", "youtube")]
        assert manager.queue == [("vid-1", "pl-9", "youtube")]

    def test_a_plain_entry_stays_jellyfin(self, manager):
        assert manager._queue_entry({"ItemId": "jf-1", "PlaylistItemId": "pl-1"}) == (
            "jf-1",
            "pl-1",
            "jellyfin",
        )

    def test_the_start_hands_the_provider_to_the_registry(self, manager):
        join(manager)
        asked = []

        class Registry:
            def play_target(self, key, ticks, provider="jellyfin"):
                asked.append((key, provider))
                return {"url": "u", "audio": False}

            def is_delegated(self, name):
                return False

        manager.providers = Registry()
        manager.playback.play_item = lambda target: None

        manager._start_item("vid-1", "pl-9", "youtube")

        assert asked == [("vid-1", "youtube")]
        assert manager.current_provider == "youtube"


class TestDelegatedStart:
    """A delegated provider (registered with no template) gets its starts
    broadcast as SyncSession.Start; the arriving playback completes the
    load exactly as any local play does."""

    def test_registration_and_start(self, manager, monkeypatch):
        join(manager)
        manager.on_provider_register(
            "pvr.kofin", {"provider": "pvr.kofin", "play": {"delegated": True}}
        )
        assert manager.providers.is_delegated("pvr.kofin")

        published = []
        monkeypatch.setattr(
            manager_module.contract,
            "publish_start",
            lambda provider, key, ticks: published.append((provider, key, ticks)),
        )
        played = []
        manager.playback.play_item = lambda target: played.append(target)

        manager._start_item("chan@123", "pl-1", "pvr.kofin")

        assert published == [("pvr.kofin", "chan@123", 0)]
        assert played == []  # the provider starts it, not the engine
        assert manager.phase == "loading"
        assert manager.current_provider == "pvr.kofin"

    def test_a_member_without_the_provider_plays_the_key_through_kofin(
        self, manager, monkeypatch
    ):
        """No pvr.kofin here: the channel's Jellyfin id plays through kofin's
        own route, and no start goes out to a provider nobody runs."""
        from kofin.syncplay import providers

        class Api:
            def item(self, item_id):
                return {"Id": item_id, "Type": "TvChannel"}

        channel_id = "c" * 32
        join(manager)
        manager.providers = providers.jellyfin_registry(Api())
        published = []
        monkeypatch.setattr(
            manager_module.contract,
            "publish_start",
            lambda provider, key, ticks: published.append((provider, key, ticks)),
        )
        played = []
        manager.playback.play_item = lambda target: played.append(target)

        manager._start_item(channel_id, "pl-1", "pvr.kofin")

        assert published == []
        assert played[0]["url"].startswith(
            "plugin://plugin.video.kofin/?mode=play&id=" + channel_id
        )
        assert manager.phase == "loading"


class TestDeferredUnpauseCleanup:
    def test_start_item_drops_a_deferred_unpause(self, manager):
        join(manager)
        manager.playback._deferred_unpause = {"Command": "Unpause"}
        manager.playback.last_command = {"Command": "Seek"}
        manager.providers = FakeProviders()

        manager._start_item("item-1", "pli-1")

        assert manager.playback._deferred_unpause is None
        assert manager.playback.last_command == {"Command": "Seek"}

    def test_detach_drops_a_deferred_unpause(self, manager):
        join(manager)
        manager.playback._deferred_unpause = {"Command": "Unpause"}
        manager.playback.last_command = {"Command": "Unpause"}

        manager._detach_playback()

        assert manager.playback._deferred_unpause is None
        assert manager.playback.last_command is None


class TestForeignPropose:
    def test_hello_declares_and_records_the_capability(self, manager):
        manager._api_raw = Recorder(
            {
                "syncplay_hello": {
                    "ProtocolVersion": 2,
                    "Capabilities": ["ExternalContent"],
                    "TimeSync": {"WebSocketPath": "/ts"},
                }
            }
        )

        manager._hello()

        assert manager._api_raw.named("syncplay_hello") == [
            ("syncplay_hello", 2, ["ExternalContent"])
        ]
        assert manager.server_external_content is True
        assert manager.timesync_ws_path == "/ts"

    def test_bus_propose_goes_out_as_a_descriptor(self, manager):
        join(manager)
        manager.server_external_content = True

        manager.on_propose(
            {
                "v": 1,
                "provider": "youtube",
                "key": "vid-1",
                "position_ticks": 50000000,
                "name": "A Video",
                "runtime_ticks": 100,
            }
        )

        assert manager._api.named("syncplay_set_new_queue_ex") == [
            (
                "syncplay_set_new_queue_ex",
                [
                    {
                        "Content": {
                            "Provider": "youtube",
                            "Key": "vid-1",
                            "Name": "A Video",
                            "RunTimeTicks": 100,
                        }
                    }
                ],
                0,
                50000000,
            )
        ]

    def test_without_the_server_capability_nothing_is_sent(self, manager):
        """Refused loudly rather than sent as a key the server would
        reject for everyone — never silently downgraded."""
        join(manager)
        manager.server_external_content = False

        manager.on_propose({"v": 1, "provider": "youtube", "key": "vid-1"})

        assert manager._api.named("syncplay_set_new_queue_ex") == []
        assert manager._api.named("syncplay_set_new_queue") == []

    def test_a_foreign_claims_local_start_proposes_a_descriptor(self, manager):
        """The adapter claimed a YouTube play; the ordinary local-start
        forward must propose it as external content, descriptor built from
        the claim."""
        join(manager)
        manager.server_external_content = True
        manager.player.playing = True
        manager.player.item = None
        manager.player.position = 12.0
        manager.on_foreign_claim(
            {
                "Id": "vid-1",
                "Provider": "youtube",
                "PlayMethod": "DirectPlay",
                "Name": "A Video",
                "RunTimeTicks": 55,
            }
        )

        manager.holds.forward()

        calls = manager._api.named("syncplay_set_new_queue_ex")
        assert len(calls) == 1
        content = calls[0][1][0]["Content"]
        assert content == {
            "Provider": "youtube",
            "Key": "vid-1",
            "Name": "A Video",
            "RunTimeTicks": 55,
        }
        assert calls[0][3] == utils.seconds_to_ticks(12.0)
