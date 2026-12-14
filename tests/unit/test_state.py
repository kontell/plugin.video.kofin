import pytest

from kofin.core import state
from tests.unit.fakes import FakeWindow


@pytest.fixture(autouse=True)
def fake_window(monkeypatch):
    FakeWindow.store = {}
    monkeypatch.setattr("xbmcgui.Window", FakeWindow)
    return FakeWindow


def test_online_round_trip():
    assert state.is_online() is False
    state.set_online(True)
    assert state.is_online() is True
    state.set_online(False)
    assert state.is_online() is False


def test_play_queue_files_are_owner_only(tmp_path, monkeypatch):
    """Transcoding URLs carry api_key=; the queue must not be world-readable."""
    import os
    import stat

    monkeypatch.setattr(state, "_queue_dir", lambda: str(tmp_path / "queue"))
    state.push_play_item({"Path": "http://s/stream?api_key=tok", "Id": "1"})
    files = list((tmp_path / "queue").iterdir())
    assert files
    mode = stat.S_IMODE(os.stat(files[0]).st_mode)
    assert mode == 0o600


def test_claim_by_path_match():
    state.push_play_item({"Path": "http://a", "Id": "1"})
    state.push_play_item({"Path": "http://b", "Id": "2"})
    claimed = state.claim_play_item("http://b")
    assert claimed is not None and claimed["Id"] == "2"
    remaining = state.claim_play_item("http://a")
    assert remaining is not None and remaining["Id"] == "1"
    assert state.claim_play_item("http://a") is None


# Kodi's path for the title it plays from a disc image (the Blu-ray menu's
# choice): bluray:// around udf:// around the image's URL.
DISC_IMAGE = (
    "http://s:8096/Videos/m1/stream.iso?static=true&mediaSourceId=m1&playSessionId=p1"
)
DISC_TITLE = (
    "bluray://udf%3a%2f%2fhttp%253a%252f%252fs%253a8096%252fVideos%252fm1"
    "%252fstream.iso%253fstatic%253dtrue%2526mediaSourceId%253dm1"
    "%2526playSessionId%253dp1%2f/BDMV/PLAYLIST/00000.mpls"
)


def test_a_disc_images_title_claims_the_image_queued():
    state.push_play_item({"Path": DISC_IMAGE, "Id": "m1"})
    assert state.claim_play_item(DISC_TITLE)["Id"] == "m1"


def test_a_disc_images_title_is_queued_as_its_image():
    state.push_play_item({"Path": DISC_IMAGE, "Id": "m1"})
    assert state.play_item_queued(DISC_TITLE)
    assert not state.play_item_queued(DISC_TITLE.replace("stream.iso", "other.iso"))


def test_unrelated_play_does_not_claim_a_failed_resolve():
    """A movie resolve can fail while Kodi starts a song (Bravia, 2026-09-28)."""
    state.push_play_item({"Path": "http://s/Videos/movie/stream", "Id": "movie"})
    song = "http://s/Audio/song/stream.flac"

    assert state.claim_play_item(song) is None
    assert state.play_item_queued("http://s/Videos/movie/stream") is True


def test_claim_on_empty_and_garbage(tmp_path, monkeypatch):
    assert state.claim_play_item("x") is None

    # A half-written or corrupt entry is skipped, not fatal: the queue is a
    # directory of files now, and one bad file must not cost the others.
    import os

    directory = state._queue_dir()
    os.makedirs(directory, exist_ok=True)
    with open(os.path.join(directory, "%019d-bad.json" % 1), "w") as handle:
        handle.write("not-json")
    assert state.claim_play_item("x") is None


def test_a_claimed_entry_cannot_be_claimed_twice():
    """os.remove is the claim: the filesystem guarantees exactly one caller
    wins, which is the mutual exclusion a window property could not give
    across processes (audit finding #12)."""
    state.push_play_item({"Path": "http://a", "Id": "1"})

    first = state.claim_play_item("http://a")
    second = state.claim_play_item("http://a")

    assert first is not None and first["Id"] == "1"
    assert second is None


def test_concurrent_claims_hand_out_each_entry_once():
    """The race the property lost: two claimers must never both get the same
    entry, and nothing queued may be resurrected."""
    import threading

    for index in range(20):
        state.push_play_item({"Path": "http://a", "Id": str(index)})

    claimed = []
    lock = threading.Lock()

    def claim_until_empty():
        while True:
            item = state.claim_play_item("http://a")
            if item is None:
                return
            with lock:
                claimed.append(item["Id"])

    threads = [threading.Thread(target=claim_until_empty) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)

    assert sorted(claimed, key=int) == [str(index) for index in range(20)]


def test_a_push_during_a_claim_is_never_lost():
    """The other half of the race: an entry pushed while a claim runs must
    still be claimable — under the property it vanished with the writeback,
    and its playback was never reported."""
    state.push_play_item({"Path": "http://old", "Id": "old"})
    claimed = state.claim_play_item("http://old")
    state.push_play_item({"Path": "http://new", "Id": "new"})

    assert claimed is not None and claimed["Id"] == "old"
    assert state.play_item_queued("http://new") is True
    fresh = state.claim_play_item("http://new")
    assert fresh is not None and fresh["Id"] == "new"


def test_stale_entries_expire_without_disturbing_a_fresh_claim():
    import os

    directory = state._queue_dir()
    os.makedirs(directory, exist_ok=True)
    stale_stamp = 1  # nanoseconds since the epoch: as old as it gets
    with open(os.path.join(directory, "%019d-old.json" % stale_stamp), "w") as handle:
        handle.write('{"Path": "http://ancient", "Id": "ancient"}')

    state.push_play_item({"Path": "http://fresh", "Id": "fresh"})

    assert state.play_item_queued("http://ancient") is False
    claimed = state.claim_play_item("http://fresh")
    assert claimed is not None and claimed["Id"] == "fresh"


def test_clear_all():
    state.set_online(True)
    state.set_playing_id("42")
    state.push_play_item({"Path": "p"})
    state.set_watching_names(["Bob"])
    state.set_menu_who(True)
    state.set_menu_syncplay(True)
    state.clear_all()
    assert state.is_online() is False
    assert state.get_playing_id() == ""
    assert state.claim_play_item("p") is None
    assert state.watching_names() == []
    assert state.menu_who() is False
    assert state.menu_syncplay() is False


def test_watching_names_round_trip():
    assert state.watching_names() == []
    state.set_watching_names(["Bob", "Dan"])
    assert state.watching_names() == ["Bob", "Dan"]
    state.set_watching_names([])
    assert state.watching_names() == []


def test_watching_names_garbage_reads_as_nobody():
    FakeWindow.store[state.PROP_WHO_NAMES] = "not-json"
    assert state.watching_names() == []
    FakeWindow.store[state.PROP_WHO_NAMES] = '{"a": 1}'
    assert state.watching_names() == []


def test_menu_visibility_round_trip():
    assert state.menu_who() is False
    assert state.menu_syncplay() is False
    state.set_menu_who(True)
    state.set_menu_syncplay(True)
    assert state.menu_who() is True
    assert state.menu_syncplay() is True
    state.set_menu_who(False)
    state.set_menu_syncplay(False)
    assert state.menu_who() is False
    assert state.menu_syncplay() is False
    assert state.PROP_MENU_WHO not in FakeWindow.store
    assert state.PROP_MENU_SYNCPLAY not in FakeWindow.store
