"""A listing limited to an age rating: ``maxrating`` on a browse URL.

Jellyfin's ``MaxOfficialRating`` does not limit a listing by itself:

* A title without a rating passes it, with ``HasParentalRating=true`` as
  well. Those are the titles that pass an impossible minimum too, and they
  are taken out.
* A rating the server does not know is no maximum at all. Asked for with
  ``HasParentalRating=false``, which any maximum overrules, such a listing is
  of unrated titles alone. An account with restrictions of its own is the
  exception, and may be listed all it may see.
* Up to 12.4 it takes the place of the account's own parental limit. So it
  only names titles here, and they are fetched without it: nobody is shown
  more than any other listing would show them.
"""

import re
from collections.abc import Iterable, Mapping
from typing import Any
from urllib.parse import urlencode

from kofin.core.api import Api
from kofin.core.urls import BASE_URL

JsonDict = dict[str, Any]

PARAM = "maxrating"

# Ids named in one request: each takes 35 characters of a request line that
# Kestrel caps at 8 KiB by default. A node of so many rows looks for them
# among as many titles.
IDS_PER_REQUEST = 200

# A minimum no title reaches.
IMPOSSIBLE = 9999

# "Rated NR" is a rating to the server, suitable for everybody.
UNRATED = re.compile(r"\s*rated[\s:]*(nr|ur|n/a|unrated|not rated)\s*", re.IGNORECASE)


def wanted(params: Mapping[str, str]) -> str:
    """The rating a listing is limited to, '' for none."""
    return params.get(PARAM, "").strip()


def items(api: Api, query: JsonDict, rating: str) -> list[JsonDict]:
    """What ``query`` lists, in its order, of the titles rated ``rating`` or
    lower; all of it without a rating."""
    if not rating:
        listed: list[JsonDict] = api.items(query).get("Items", [])
        return listed
    limit = query.get("Limit")
    scope = dict(query, Limit=IDS_PER_REQUEST) if limit else query
    ids = _within(api, scope, rating)
    step = limit or IDS_PER_REQUEST
    shown: JsonDict = {k: query[k] for k in ("Fields", "ImageTypeLimit") if k in query}
    found: list[JsonDict] = []
    for at in range(0, len(ids), step):
        named = ids[at : at + step]
        answer = api.items(dict(shown, Ids=",".join(named))).get("Items", [])
        by_id = {item.get("Id"): item for item in answer}
        found += [by_id[item_id] for item_id in named if item_id in by_id]
        if limit and len(found) >= limit:
            break
    return found[:limit]


def rows(api: Api, listed: list[JsonDict], rating: str) -> list[JsonDict]:
    """``listed``, from a route that takes no rating, without the titles
    rated higher than ``rating`` or not at all; all of it without a rating."""
    if not rating:
        return listed
    ids = list(dict.fromkeys(item["Id"] for item in listed if item.get("Id")))
    kept: set[str] = set()
    for at in range(0, len(ids), IDS_PER_REQUEST):
        named = ",".join(ids[at : at + IDS_PER_REQUEST])
        kept.update(_within(api, {"Ids": named}, rating))
    return [item for item in listed if item.get("Id") in kept]


def links(
    params: Mapping[str, str], entries: Iterable[tuple[str, Any, bool]]
) -> list[tuple[str, Any, bool]]:
    """A listing's entries, whose browse links keep the limit it has."""
    rating = wanted(params)
    if not rating:
        return list(entries)
    suffix = "&" + urlencode({PARAM: rating})
    browse = BASE_URL + "?mode=browse&"
    return [
        (path + suffix if path.startswith(browse) else path, li, folder)
        for path, li, folder in entries
    ]


def _within(api: Api, scope: JsonDict, rating: str) -> list[str]:
    """The ids of the titles in ``scope`` rated ``rating`` or lower, in its
    order."""

    def light(asked: JsonDict, **limits: Any) -> list[JsonDict]:
        bare = {
            "Fields": "",
            "EnableImages": False,
            "EnableUserData": False,
            "EnableTotalRecordCount": False,
        }
        found: list[JsonDict] = api.items({**asked, **bare, **limits}).get("Items", [])
        return [item for item in found if item.get("Id")]

    named = [
        item["Id"]
        for item in light(scope, MaxOfficialRating=rating, HasParentalRating=False)
        if not UNRATED.fullmatch(str(item.get("OfficialRating") or ""))
    ]
    if not named:
        return []
    few = len(named) <= IDS_PER_REQUEST
    among = {"Ids": ",".join(named)} if few else scope
    unrated = {item["Id"] for item in light(among, MinOfficialRating=IMPOSSIBLE)}
    return [item_id for item_id in named if item_id not in unrated]
