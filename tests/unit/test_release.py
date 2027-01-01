"""The release year: four digits wherever a listing, a file name or an NFO
takes it from the server."""

from unittest.mock import Mock

import pytest

from kofin.core.release import release_year
from kofin.downloads import export, files
from kofin.plugin import listitems


@pytest.mark.parametrize(
    "sent, year",
    [
        (2018, 2018),
        (20180915, 2018),  # a DATE tag of YYYYMMDD
        ("20180915", 2018),
        (201809, 2018),
        (1888, 1888),
        (None, 0),
        (0, 0),
        (1, 0),  # Jellyfin's "no date"
        (-5, 0),
        ("n/a", 0),
    ],
)
def test_a_year_is_four_digits_or_none(sent, year):
    assert release_year({"ProductionYear": sent}) == year


def test_an_item_without_the_field_has_no_year():
    assert release_year({}) == 0


@pytest.mark.parametrize("kind", ["Movie", "MusicVideo", "Audio"])
def test_a_listing_row_shows_the_year_of_a_whole_date(monkeypatch, kind):
    tag = Mock()
    monkeypatch.setattr("xbmcgui.ListItem.getVideoInfoTag", lambda self: tag)
    monkeypatch.setattr("xbmcgui.ListItem.getMusicInfoTag", lambda self: tag)
    item = {"Id": "a", "Type": kind, "Name": "A", "ProductionYear": 20180915}
    listitems.build(item, "http://s")
    tag.setYear.assert_called_once_with(2018)
    tag.reset_mock()
    listitems.build(dict(item, ProductionYear=1), "http://s")
    tag.setYear.assert_not_called()


def test_a_download_is_named_and_described_by_the_year():
    film = {"Type": "Movie", "Name": "Heat", "ProductionYear": 19951215}
    assert files.item_dirs(film) == ("Movies/Heat (1995)", None)
    assert "<year>1995</year>" in export.movie_nfo(film)
    assert "<year>1995</year>" in export.tvshow_nfo(film)
    assert "<year>1995</year>" in export.album_nfo(film)
    assert "<year>" not in export.movie_nfo(dict(film, ProductionYear=0))
