"""Test doubles for the Kodi API surfaces kofin touches."""

import threading
from datetime import datetime

from kofin.service.ports import DialogRefused


class FakeAddon:
    """Stands in for xbmcaddon.Addon with a dict-backed settings store."""

    store: dict[str, str] = {}

    def __init__(self, addon_id: str = "") -> None:
        self.addon_id = addon_id

    def getSetting(self, setting_id: str) -> str:
        return self.store.get(setting_id, "")

    def setSetting(self, setting_id: str, value: str) -> None:
        self.store[setting_id] = value

    def getSettingBool(self, setting_id: str) -> bool:
        return self.store.get(setting_id) == "true"

    def setSettingBool(self, setting_id: str, value: bool) -> None:
        self.store[setting_id] = "true" if value else "false"

    def getSettingInt(self, setting_id: str) -> int:
        return int(self.store.get(setting_id, "0") or "0")

    def getAddonInfo(self, info: str) -> str:
        return {"version": "0.1.0", "path": "/tmp/kofin"}.get(info, "")

    def getLocalizedString(self, string_id: int) -> str:
        return "string-%d" % string_id


class FakeWindow:
    """Stands in for xbmcgui.Window property storage."""

    store: dict[str, str] = {}

    def __init__(self, window_id: int = 0) -> None:
        self.window_id = window_id

    def getProperty(self, key: str) -> str:
        return self.store.get(key, "")

    def setProperty(self, key: str, value: str) -> None:
        self.store[key] = value

    def clearProperty(self, key: str) -> None:
        self.store.pop(key, None)


class FakeApi:
    """Answers Api methods from canned values.

    ``FakeApi(item=DTO, users=USERS)`` — a plain value is returned as-is, a
    callable is called with the arguments, an Exception instance is raised.
    Every call is recorded in ``calls`` as ``(method, args, kwargs)``;
    ``args("users")`` filters one method's positional args. Unconfigured
    methods raise AttributeError, so a test fakes only the surface it
    means to.
    """

    server = "http://server:8096"
    user_id = "user1"
    device_id = "dev1"

    def __init__(self, **methods):
        self._methods = methods
        self.calls = []

    def args(self, name):
        return [call[1] for call in self.calls if call[0] == name]

    def set_response(self, name, value):
        """Reconfigure one method after construction (a test turning the
        server hostile mid-flight)."""
        self._methods[name] = value

    def __getattr__(self, name):
        if name.startswith("_") or name not in self.__dict__.get("_methods", {}):
            raise AttributeError(name)
        value = self._methods[name]

        def _call(*a, **k):
            # A configured Exception is "the server refused": raised without
            # recording, so .calls holds only what the server accepted.
            if isinstance(value, Exception):
                raise value
            self.calls.append((name, a, k))
            if callable(value):
                return value(*a, **k)
            return value

        return _call


class FakeDialog:
    """Records every dialog raised; answers from constructor knobs.
    ``select()`` pops from ``select_answers``; ``multiselect()``/``yesno()``
    return their fixed results."""

    def __init__(self, multiselect=None, yesno=True, selects=()):
        self.multiselect_result = multiselect
        self.yesno_result = yesno
        self.select_answers = list(selects)
        self.multiselects = []  # (heading, choices, preselect)
        self.selects = []  # (heading, choices, preselect)
        self.textviewers = []  # (heading, text)
        self.yesnos = []  # (heading, message)
        self.notifications = []  # message

    def multiselect(self, heading, choices, **kwargs):
        self.multiselects.append((heading, list(choices), kwargs.get("preselect")))
        return self.multiselect_result

    def select(self, heading, choices, **kwargs):
        self.selects.append((heading, list(choices), kwargs.get("preselect")))
        return self.select_answers.pop(0) if self.select_answers else -1

    def textviewer(self, heading, text, **kwargs):
        self.textviewers.append((heading, text))

    def yesno(self, heading, message, **kwargs):
        self.yesnos.append((heading, message))
        return self.yesno_result

    def input(self, heading, defaultt="", **kwargs):
        return ""

    def ok(self, *args, **kwargs):
        pass

    def notification(self, heading=None, message=None, *args, **kwargs):
        self.notifications.append(message)


class FakeLibrary:
    """The one service-side Library stand-in (service/ports.py LibraryPort).

    Lifecycle flags are constructor knobs; everything the service asks of it
    is recorded.
    """

    ident = None  # a real Thread carries one; the teardown dump follows it

    def __init__(
        self, alive=False, startup_done=True, stop_thread=False, workers=False
    ):
        self._alive = alive
        self._workers = workers
        self.startup_done = startup_done
        self.stop_thread = stop_thread
        self.commands = []
        self.payloads = []
        self.applied = []
        self.stopped = 0
        self.joined = []

    def is_alive(self):
        return self._alive

    def start(self):
        self._alive = True

    def join(self, timeout=None):
        self.joined.append(timeout)

    def workers_alive(self):
        return self._workers

    def stop_client(self):
        self.stopped += 1

    def enqueue_command(self, command, data=None):
        self.commands.append(command)
        self.payloads.append(dict(data) if isinstance(data, dict) else data)

    def userdata(self, data):
        self.applied.append(data)


class LaterInterpreterDatetime(datetime):
    """``datetime`` in a Kodi on Python 3.11, in any interpreter after the
    first that parsed a date: ``strptime`` calls into the ``_strptime``
    module of an interpreter that is gone."""

    @classmethod
    def strptime(cls, date_string, format):
        raise TypeError("'NoneType' object is not callable")


def _time_object(ms):
    """Milliseconds as JSON-RPC's Global.Time."""
    seconds, millis = divmod(int(ms), 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return {
        "hours": hours,
        "minutes": minutes,
        "seconds": seconds,
        "milliseconds": millis,
    }


def player_ops_rpc(get_player):
    """A stand-in for ``xbmc.executeJSONRPC`` that drives a fake player.

    kofin stops, pauses and resumes the player through JSON-RPC rather than
    the Python bindings, whose ``stop()`` and ``pause()`` can deadlock Kodi,
    so a fake player is driven from here. A pause or a toggle is the fake's
    own ``pause()`` where it has one, so its latency and its record of
    toggles apply as they would to a binding call.

    ``get_player`` is a callable returning the fake player, so a fixture can
    hand over one that is created later.
    """
    import json

    def rpc(query):
        payload = json.loads(query)
        method = payload.get("method")
        params = payload.get("params") or {}
        player = get_player()

        if method == "Player.GetActivePlayers":
            if player is None or not getattr(player, "playing", False):
                return json.dumps({"result": []})

            audio = getattr(player, "audio", False)
            return json.dumps({"result": [{"playerid": 0 if audio else 1}]})

        if method == "Player.GetProperties":
            paused = bool(getattr(player, "paused", False)) if player else False
            result = {"speed": 0 if paused else 1}
            wanted = params.get("properties") or []
            if "time" in wanted or "presentationtime" in wanted:
                # The player's time, and the stream's own clock
                # (presentationtime) when the fake has one; null without.
                ms = int(round(float(getattr(player, "position", 0.0) or 0.0) * 1000))
                offset = getattr(player, "presentation_offset_ms", None)
                result["time"] = _time_object(ms)
                result["presentationtime"] = (
                    None if offset is None else _time_object(ms + int(offset))
                )
            if "tempo" in wanted:
                result["tempo"] = getattr(player, "tempo", 1.0)
            return json.dumps({"result": result})

        if method == "Player.Stop":
            if player is not None:
                if hasattr(player, "actions"):
                    player.actions.append("stop")
                player.playing = False

            return json.dumps({"result": "OK"})

        if method == "Player.PlayPause":
            if player is not None and "play" in params:
                play = params["play"]
                toggle = getattr(player, "pause", None)
                # Kodi toggles for "toggle", and for False only while playing.
                if play == "toggle" or (play is False and not player.paused):
                    if callable(toggle):
                        toggle()
                    else:
                        player.paused = not player.paused
                elif play is True:
                    player.paused = False

            return json.dumps({"result": {"speed": 1}})

        return json.dumps({"result": {}})

    return rpc


class InstantEvent(threading.Event):
    """An Event whose waits return at once, as Kodistubs' xbmc.sleep did:
    SyncPlay's waits between player reads (``SyncPlayManager.halted``) cost
    a test nothing, and halt() still ends them."""

    def wait(self, timeout=None):
        return self.is_set()


def refused_modal(kind):
    """Service.modal once the service is stopping: the dialog never opens."""
    raise DialogRefused(kind)
