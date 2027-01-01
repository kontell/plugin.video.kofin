"""The release year of a Jellyfin item, as Kodi can hold it. No Kodi imports."""

from collections.abc import Mapping
from typing import Any


def release_year(item: Mapping[str, Any]) -> int:
    """``ProductionYear`` as four digits, 0 when there is none to be had.

    Kodi keeps a release year as text and reads it back only at four
    characters. Jellyfin takes the number in a file's date tag for the year,
    so a tag of YYYYMMDD arrives whole, its year in front.
    """
    try:
        year = int(item.get("ProductionYear") or 0)
    except (TypeError, ValueError):
        return 0
    if year > 9999:
        year = int(str(year)[:4])
    return year if year >= 1000 else 0
