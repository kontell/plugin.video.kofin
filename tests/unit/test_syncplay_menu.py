"""The SyncPlay menu's dialogs and the service's stop."""

import threading
from contextlib import contextmanager

import pytest

from kofin.service.ports import DialogRefused
from kofin.syncplay import ui
from tests.unit.fakes import FakeAddon, FakeWindow


@pytest.fixture(autouse=True)
def kodi_fakes(monkeypatch):
    FakeAddon.store = {}
    FakeWindow.store = {}
    monkeypatch.setattr("xbmcaddon.Addon", FakeAddon)
    monkeypatch.setattr("xbmcgui.Window", FakeWindow)


class MenuManager:
    """What the menu reads and calls on the manager."""

    def __init__(self, in_group=False, refuse_from=None):
        self._in_group = in_group
        # The service's modal refuses every dialog from this one on.
        self.refuse_from = refuse_from
        self.halted = threading.Event()
        self.opened = []
        self.calls = []
        self.group = {"GroupName": "Ours"} if in_group else None
        self.members = []
        self.ignore_wait = False

    @contextmanager
    def modal(self, kind):
        if self.refuse_from is not None and len(self.opened) >= self.refuse_from:
            raise DialogRefused(kind)
        self.opened.append(kind)
        yield

    def in_group(self):
        return self._in_group

    def list_groups(self):
        return [{"GroupId": "g1", "GroupName": "G", "State": "Idle"}]

    def join_group(self, group_id):
        self.calls.append(("join", group_id))

    def new_group(self, name):
        self.calls.append(("new", name))

    def refresh_group_info(self):
        pass

    def leave_group(self):
        self.calls.append("leave")


class MenuDialog:
    """Answers each select with the next of ``answers``; ``then`` runs as it
    answers, which is where a test halts the manager."""

    def __init__(self, answers, then=None, typed="Typed"):
        self.answers = list(answers)
        self.then = then
        self.typed = typed

    def __call__(self):
        return self

    def select(self, heading, options, *args, **kwargs):
        if self.then is not None:
            self.then()
        return self.answers.pop(0)

    def input(self, heading, defaultt="", *args, **kwargs):
        if self.then is not None:
            self.then()
        return self.typed

    def ok(self, *args, **kwargs):
        return True


def test_the_menu_opens_its_dialogs_through_the_service_modal(monkeypatch):
    """So that the service's teardown closes them."""
    manager = MenuManager()
    monkeypatch.setattr(ui.xbmcgui, "Dialog", MenuDialog([1]))

    ui.show_menu(manager)

    assert manager.opened == ["selectdialog", "virtualkeyboard"]
    assert manager.calls == [("new", "Typed")]


def test_a_join_answered_after_halt_joins_nothing(monkeypatch):
    """The service halts SyncPlay before it closes the menu: what the closed
    dialog returns is not the viewer's choice."""
    manager = MenuManager()
    monkeypatch.setattr(ui.xbmcgui, "Dialog", MenuDialog([0], then=manager.halted.set))

    ui.show_menu(manager)

    assert manager.calls == []


def test_a_group_name_typed_after_halt_makes_no_group(monkeypatch):
    manager = MenuManager()
    dialog = MenuDialog([1])
    monkeypatch.setattr(ui.xbmcgui, "Dialog", dialog)
    dialog.then = lambda: manager.halted.set() if not dialog.answers else None

    ui.show_menu(manager)

    assert manager.calls == []


def test_a_group_menu_answered_after_halt_leaves_nothing(monkeypatch):
    manager = MenuManager(in_group=True)
    monkeypatch.setattr(ui.xbmcgui, "Dialog", MenuDialog([0], then=manager.halted.set))

    ui.show_menu(manager)

    assert manager.opened == ["selectdialog"]
    assert manager.calls == []


@pytest.mark.parametrize(
    "in_group, refuse_from, opened",
    [(False, 0, []), (False, 1, ["selectdialog"]), (True, 0, [])],
)
def test_a_refused_dialog_ends_the_menu(monkeypatch, in_group, refuse_from, opened):
    """Once the service is stopping its modal refuses a dialog, and the menu
    ends there: at the list of groups, at the name of a new group, or at the
    group's own menu."""
    manager = MenuManager(in_group=in_group, refuse_from=refuse_from)
    monkeypatch.setattr(ui.xbmcgui, "Dialog", MenuDialog([1]))

    ui.show_menu(manager)

    assert manager.opened == opened
    assert manager.calls == []
