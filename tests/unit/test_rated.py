"""A listing limited to an age rating, against a Jellyfin that answers the
rating parameters as its repository does."""

from urllib.parse import parse_qs, urlencode, urlsplit

import pytest

from kofin.plugin import browse, rated
from kofin.plugin.router import Request
from tests.unit.fakes import FakeAddon, FakeWindow

SCORES = {"G": 0, "GB-U": 0, "Rated NR": 0, "PG": 10, "PG-13": 13, "R": 17}


def score(rating):
    """None for a rating the server does not know, which is none at all."""
    text = str(rating)
    return int(text) if text.isdigit() else SCORES.get(text)


class Jellyfin:
    """``titles`` are (id, rating) in listing order. ``own`` is the account's
    parental limit and ``blocks`` its "block items with no rating". A server
    that ``tightens`` (13 on) lets a maximum lower the account's limit, and
    one up to 12.4 puts it in the limit's place."""

    server = "http://s:8096"

    def __init__(self, titles, own=None, blocks=False, tightens=False):
        self.titles, self.own, self.blocks = titles, own, blocks
        self.tightens = tightens
        self.asked = []

    def _passes(self, rating, params):
        value = score(rating)
        most, least = self.own, None
        if "MaxOfficialRating" in params:
            most = score(params["MaxOfficialRating"])
            if self.tightens:
                limits = [v for v in (most, self.own) if v is not None]
                most = min(limits) if limits else None
        if "MinOfficialRating" in params:
            least = score(params["MinOfficialRating"])
        within = value is None or (
            (most is None or value <= most) and (least is None or value >= least)
        )
        if self.blocks:
            return within and value is not None
        if most is None and least is None and params.get("HasParentalRating") is False:
            return value is None
        return within

    def items(self, params):
        self.asked.append(params)
        assert len(urlencode(params)) < 7600
        titles = [t for t in self.titles if self._passes(t[1], params)]
        if "Ids" in params:
            # In an order of its own, as a query by ids answers.
            titles = sorted(t for t in titles if t[0] in params["Ids"].split(","))
        titles = titles[: params.get("Limit")]
        kind = params.get("IncludeItemTypes", "Movie")
        return {
            "Items": [
                {"Id": i, "Name": i, "Type": kind, "OfficialRating": rating}
                for i, rating in titles
            ]
        }

    def next_up(self, view_id, fields):
        return {"Items": [{"Id": i, "Type": "Episode"} for i, _ in self.titles]}


def title(n):
    return "%032x" % n


LIBRARY = [
    (title(9), "R"),
    (title(8), "G"),
    (title(7), None),
    (title(6), "PG"),
    (title(5), "NR"),
    (title(4), "GB-U"),
    (title(3), "PG-13"),
    (title(2), "Rated NR"),
    (title(1), "18"),
]
ALL = {"Fields": "Overview", "ImageTypeLimit": 1, "IncludeItemTypes": "Movie"}


def names(items):
    return [int(item["Id"], 16) for item in items]


@pytest.mark.parametrize(
    "rating, listed",
    [
        ("0", [8, 4]),
        ("7", [8, 4]),
        ("PG", [8, 6, 4]),
        ("PG-13", [8, 6, 4, 3]),
        ("18", [9, 8, 6, 4, 3, 1]),
    ],
)
def test_a_listing_holds_what_is_rated_up_to_it_in_its_order(rating, listed):
    """And nothing without a rating, however the server spells that."""
    assert names(rated.items(Jellyfin(LIBRARY), ALL, rating)) == listed


def test_without_a_rating_a_listing_is_asked_for_as_ever():
    api = Jellyfin(LIBRARY)
    assert names(rated.items(api, ALL, "")) == [9, 8, 7, 6, 5, 4, 3, 2, 1]
    assert api.asked == [ALL]
    listed = [{"Id": "a"}]
    assert rated.rows(api, listed, "") is listed and len(api.asked) == 1


def test_a_rating_the_server_does_not_know_lists_nothing():
    """It is no limit at all to Jellyfin."""
    assert rated.items(Jellyfin(LIBRARY), ALL, "PG 13 or so") == []
    assert rated.rows(Jellyfin(LIBRARY), [{"Id": title(9)}], "nonsense") == []


@pytest.mark.parametrize("tightens", [False, True])
@pytest.mark.parametrize("limit", [None, 2])
def test_the_accounts_own_limit_is_never_lifted(limit, tightens):
    query = dict(ALL, Limit=limit) if limit else ALL
    child = Jellyfin(LIBRARY, own=7, tightens=tightens)
    assert names(rated.items(child, query, "18")) == [8, 4]
    listed = [{"Id": title(8)}, {"Id": title(4)}]
    assert rated.rows(child, listed, "18") == listed


@pytest.mark.parametrize("tightens", [False, True])
def test_an_account_that_blocks_unrated_titles_has_its_listing(tightens):
    """Such an account is answered every rated title where others are
    answered the unrated ones."""
    account = Jellyfin(LIBRARY, blocks=True, tightens=tightens)
    assert names(rated.items(account, ALL, "PG")) == [8, 6, 4]


@pytest.mark.parametrize("tightens", [False, True])
@pytest.mark.parametrize("own, blocks", [(13, True), (13, False), (None, True)])
def test_an_unknown_rating_shows_a_restricted_account_no_more_than_it_may_see(
    own, blocks, tightens
):
    account = Jellyfin(LIBRARY, own, blocks, tightens)
    may_see = names(account.items({})["Items"])
    assert set(names(rated.items(account, ALL, "nonsense"))) <= set(may_see)


def test_a_node_of_so_many_finds_them_past_the_titles_it_passes_over():
    """Twenty-five of the newest, when the newest sixty have no rating yet."""
    titles = [(title(500 - n), None if n < 60 else "PG") for n in range(400)]
    api = Jellyfin(titles)
    found = rated.items(api, dict(ALL, Limit=25), "12")
    assert names(found) == list(range(440, 415, -1))
    assert [p.get("Limit") for p in api.asked] == [rated.IDS_PER_REQUEST, None, None]
    assert [len(p["Ids"].split(",")) for p in api.asked[2:]] == [25]


def test_it_looks_no_further_than_as_many_titles_as_a_request_names():
    """A widget over a library without ratings is not the whole library's
    worth of requests: it comes up short."""
    titles = [(title(n), None if n < 190 else "PG") for n in range(400)]
    api = Jellyfin(titles)
    found = rated.items(api, dict(ALL, Limit=25), "12")
    assert names(found) == list(range(190, 200)) and len(api.asked) == 3


def test_a_library_is_fetched_by_as_many_ids_as_a_request_holds():
    titles = [(title(n), "R" if n % 5 == 0 else "PG") for n in range(1, 1001)]
    api = Jellyfin(titles)
    assert names(rated.items(api, ALL, "12")) == [n for n in range(1, 1001) if n % 5]
    # The ids alone, without a word about each, and the rows as any listing.
    light, rows = api.asked[:2], api.asked[2:]
    assert all(p["Fields"] == "" and not p["EnableUserData"] for p in light)
    assert all("Ids" not in p for p in light) and len(rows) == 4
    assert all(p["Fields"] == "Overview" and "Limit" not in p for p in rows)
    assert not any("MaxOfficialRating" in p for p in rows)


def test_rows_of_another_route_keep_their_order_and_their_repeats():
    """A playlist holds a title twice."""
    listed = [{"Id": title(n)} for n in (6, 9, 8, 6, 7)]
    assert names(rated.rows(Jellyfin(LIBRARY), listed, "PG")) == [6, 8, 6]


@pytest.fixture
def directory(monkeypatch):
    monkeypatch.setattr("xbmcaddon.Addon", FakeAddon)
    monkeypatch.setattr("xbmcgui.Window", FakeWindow)
    FakeAddon.store, FakeWindow.store = {}, {}
    entries = []
    monkeypatch.setattr(
        "xbmcplugin.addDirectoryItems", lambda h, added, n: entries.extend(added)
    )
    return entries


def _browse(monkeypatch, api, **params):
    monkeypatch.setattr(browse, "_api", lambda: api)
    url = "plugin://plugin.video.kofin/"
    browse.browse(Request(url, 1, dict({"mode": "browse"}, **params)))


def _params(entry):
    return {k: v[0] for k, v in parse_qs(urlsplit(entry[0]).query).items()}


@pytest.mark.parametrize(
    "node",
    [
        {"type": "movies", "folder": "all"},
        {"type": "movies", "folder": "unwatched"},
        {"type": "movies", "folder": "genre-g1"},
        {"type": "movies", "folder": "recent"},
        {"type": "movies", "folder": "random"},
        {"type": "tvshows", "folder": "nextup"},
        {"type": "boxset", "folder": "b1"},
        {"type": "recordings", "folder": "children"},
    ],
)
def test_every_listing_of_the_browse_route_is_limited(monkeypatch, directory, node):
    _browse(monkeypatch, Jellyfin(LIBRARY), maxrating=" PG ", **node)
    assert [int(_params(entry)["id"], 16) for entry in directory] == [8, 6, 4]
    assert all("maxrating" not in _params(entry) for entry in directory)


def test_a_limited_listing_asks_what_its_node_asks(monkeypatch, directory):
    api = Jellyfin(LIBRARY)
    _browse(monkeypatch, api, type="movies", folder="genre-g1", view="v", maxrating="7")
    first = api.asked[0]
    assert (first["GenreIds"], first["ParentId"]) == ("g1", "v")
    assert first["MaxOfficialRating"] == "7"


class Menus(Jellyfin):
    def genres(self, view_id, types):
        return {"Items": [{"Id": "g1", "Name": "Drama", "Type": "Genre"}]}

    def filters(self, view_id, types):
        return {"Years": [1999], "Tags": ["night & fog"]}


@pytest.mark.parametrize("folder", ["genres", "years", "tags", "alpha", ""])
def test_a_menu_passes_the_limit_on(monkeypatch, directory, folder):
    """Genres up to twelve are no use if what a genre opens is not."""
    _browse(monkeypatch, Menus([]), type="movies", folder=folder, maxrating="PG-13")
    assert directory
    for entry in directory:
        assert _params(entry)["mode"] == "browse"
        assert _params(entry)["maxrating"] == "PG-13"
    del directory[:]
    _browse(monkeypatch, Menus([]), type="movies", folder=folder)
    assert directory and not any("maxrating" in _params(e) for e in directory)


def test_a_collection_opens_with_the_limit_it_was_listed_under(monkeypatch, directory):
    """A collection takes the lowest rating of the films in it."""

    class Collections(Jellyfin):
        def items(self, params):
            answer = super().items(params)
            for item in answer["Items"]:
                item.update(Type="BoxSet", IsFolder=True)
            return answer

    _browse(
        monkeypatch, Collections(LIBRARY), type="movies", folder="sets", maxrating="7"
    )
    assert [_params(entry)["maxrating"] for entry in directory] == ["7", "7"]
    assert _params(directory[0])["type"] == "boxset"
