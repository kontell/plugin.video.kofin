"""A Kodi library stand-in for the public-API backend's unit tests.

It answers the JSON-RPC methods the backend uses, imports rows from the
store the way the scanner would -- from the pinned committed generation, per
scanner directory -- and keeps the few rules the backend relies on: a direct
scan of a show folder only adds episodes to a show that already exists,
``clearmode: "remove"`` deletes everything filed under the path and the sets
it empties, a refresh files the row again under a new id (a show refreshed
without its episodes keeps its row), a movie's version files are filed as
versions of it, and ``Clean`` asks the add-on about every
version and extra below its directory and drops sets no movie links. It is
the Kodi 23 that carries kontell/xbmc #1-#13.

The music side keeps the music scanner's rules: a scan of a directory
replaces that directory's songs with the listing, a song already on the path
keeps its id, play count and last played, a new song's play count is zero
whatever its tag says, albums and artists are derived from the songs' tags
and vanish with their last song, no art is taken from a plugin listing, and
a scan of a root walks every folder the root lists. Songs are numbered as
SQLite numbers them without AUTOINCREMENT (Kodi 22), from the highest id left
in the table, and one re-added under an id a song of the same scan was given
is dropped.
"""

import copy
import re
from collections import OrderedDict
from urllib.parse import parse_qs, urlsplit


from kofin.sync.backends.api import (
    capabilities,
    metadata,
    native,
    paths,
    provider,
    walk,
)
from kofin.sync.backends.api.kinds import FEATURE_FIELDS, NAMES

SERVER = "http://fixture.invalid"


def _like(text):
    return "".join(c.lower() if c.isascii() else c for c in text)


def filed_under(file, rule):
    """Whether a row's file answers a filter rule on its path or its file
    name, the two fields the backend filters by."""
    if "and" in rule:
        return all(filed_under(file, part) for part in rule["and"])
    directory, _, name = file.rpartition("/")
    subject = name if rule["field"] == "filename" else directory + "/"
    if rule["operator"] == "startswith":
        return subject.startswith(rule["value"])
    if rule["operator"] == "contains":
        return rule["value"] in subject
    if rule["operator"] == "doesnotcontain":
        return rule["value"] not in subject
    raise RuntimeError("Kodi refused the filter")


# The kinds Kodi keeps one release date for.
RELEASED = ("Movie", "MusicVideo")


def release(row, sent):
    """The release date and year a row reads back once ``sent`` is stored:
    one column, a full date or a number, which reads back as a year only at
    four characters. A full date outranks a year sent after it, a year of 0
    is ignored, and an empty date takes a full date off and leaves a bare
    year (SetMovieDetails, CVideoInfoTag::SetYear, SetDetailsForMovie)."""
    date, year = row.get("premiered") or "", row.get("year") or 0
    if "premiered" in sent:
        if sent["premiered"]:
            date, year = sent["premiered"], int(sent["premiered"][:4])
        elif date:
            date, year = "", 0
    elif sent.get("year") and not date:
        year = sent["year"] if len(str(sent["year"])) == 4 else 0
    return {"premiered": date, "year": year}


class Kodi:
    def __init__(self, store):
        self.store = store
        self.key = store.namespace
        self.rows = {kind: {} for kind in NAMES}
        self.bindings = {}
        self.recursive = {}
        self.next_id = 1
        self.calls = []
        # The video sources the user added, as Files.GetSources lists them.
        self.sources = []
        self.fail = ""
        self.accept_without_apply = False
        self.monitor = None
        self.scanned = []
        # Music: songs by Kodi id; albums and artists derived from them.
        self.songs = {}
        self.albums = {}
        self.artists = {}
        self.music_scanned = []
        # Every album directory a music scan went into, in order, and every
        # one a part listed the missing songs of.
        self.music_folders = []
        self.music_missing = []
        # The songs a scan could not add: their id was taken.
        self.dropped = []
        # The paths whose id the running scan has in its cache (AddPath).
        self.path_cache = set()
        self.holding = False
        # A directory whose listing the fake should take from here instead
        # of the store (a failed or foreign listing), or drop entirely.
        self.listings = {}
        # Movie versions and extras: Kodi's settings, the folders the pass
        # had Kodi list (its directory cache), each binding's folder-names
        # flag, the extras filed on a movie row, and the extras folders a
        # scan turned into phantom discs instead.
        self.settings = {"videolibrary.ignorevideoextras": True}
        # Whether a scan files the season art a show's listing offers
        # (videolibrary.artworklevel: all of it at "maximum", none at "none").
        self.files_season_art = True
        # "Download actor thumbnails" as each video scan found it.
        self.scan_actor_thumbs = []
        self.listed = []
        # Kodi's directory cache of plugin listings: fifty, the least
        # recently used dropped (DirectoryCache.cpp), filled by the pass's
        # own listings and by the folders a scan lists.
        self.dircache = OrderedDict()
        # The directories that matter for a scan's existence check: a
        # scanned movies root, and what a forget request took out of it.
        self.cached = set()
        self.forgotten = []
        self.skipped = []
        self.dirnames = {}
        self.noupdate = {}
        self.extras = {}
        # The URL of each extra filed on a movie row, beside its name, and
        # the version files Kodi filed under a movie: (url, label).
        self.extra_files = {}
        self.versions = {}
        self.cleaned = []
        self.phantoms = []

    # -- helpers ---------------------------------------------------------------

    def _id(self):
        self.next_id += 1
        return self.next_id - 1

    def owned(self, kind):
        """item id -> row for every row this store owns, by unique id."""
        prefix = self.key + ":"
        result = {}
        for row in self.rows[kind].values():
            uid = (row.get("uniqueid") or {}).get("kofin", "")
            if uid.startswith(prefix):
                result[uid[len(prefix) :]] = row
        return result

    def _collections(self):
        return metadata.collections_of(
            r.item for r in self.store.records(kind="BoxSet").values()
        )

    def imported(self, record, seasons=(), set_name=None):
        kind = record.kind
        row = metadata.details(
            record.item,
            SERVER,
            self.key,
            record.library,
            " / ",
            seasons,
            set_name,
            features=capabilities.features(),
        )
        row[METHODS[kind][0]] = self._id()
        if kind in RELEASED:
            row.update(release({}, row))
        if kind == "Movie":
            row.setdefault("set", "")
        if kind == "Series":
            row["file"] = paths.show_dir(self.key, record.library, record.item_id)
        else:
            row["file"] = paths.playback_url(
                self.key, kind, record.library, record.item_id, record.parent_id
            )
        if set_name:
            self._set_row(set_name)
        return row

    def _set_row(self, title):
        for row in self.rows["BoxSet"].values():
            if row["title"] == title:
                return row
        # sets.idSet is a plain rowid, numbered from the highest one left: a
        # set made again after it was deleted takes the number it had.
        setid = max(self.rows["BoxSet"], default=0) + 1
        row = {"setid": setid, "title": title, "plot": "", "art": {}}
        self.rows["BoxSet"][setid] = row
        return row

    def _season_row(self, tvshowid, number, name="", plot=""):
        for row in self.rows["Season"].values():
            if row["tvshowid"] == tvshowid and row["season"] == number:
                return row
        row = {
            "seasonid": self._id(),
            "season": number,
            "title": name or "Season %d" % number,
            "plot": plot,
            "art": {},
            "tvshowid": tvshowid,
        }
        self.rows["Season"][row["seasonid"]] = row
        return row

    def _import_show(self, record):
        seasons = [
            r.item
            for r in self.store.records(
                kind="Season", parent_id=record.item_id
            ).values()
        ]
        row = self.imported(record, seasons)
        self.rows["Series"][row["tvshowid"]] = row
        for season in seasons:
            if season.get("IndexNumber") is not None:
                # addSeason carries a plot only with kontell/xbmc #6.
                plot = (season.get("Overview") or "").strip(metadata.ASCII_SPACE)
                filed = self._season_row(
                    row["tvshowid"],
                    int(season["IndexNumber"]),
                    metadata.season_title(season),
                    plot if "season_plot" in capabilities.features() else "",
                )
                # What the show's tag offered under the season's number
                # (addAvailableArtwork), filed with the show at Kodi's
                # artwork level "maximum" and not at "none".
                if self.files_season_art:
                    filed["art"].update(metadata.own_art(season, SERVER))
        return row

    def _import_episodes(self, show_row, library, series_id):
        present = self.owned("Episode")
        for item_id, record in sorted(
            self.store.records(kind="Episode", parent_id=series_id).items()
        ):
            if item_id in present or record.library != library:
                continue
            numbers = metadata.episode_numbers(record.item)
            if numbers is None:
                continue
            row = self.imported(record)
            row["tvshowid"] = show_row["tvshowid"]
            row["seasonid"] = self._season_row(show_row["tvshowid"], numbers["season"])[
                "seasonid"
            ]
            self.rows["Episode"][row["episodeid"]] = row

    def _cache(self, directory):
        self.dircache.pop(directory, None)
        self.dircache[directory] = True
        while len(self.dircache) > 50:
            self.dircache.popitem(last=False)

    def _in_cache(self, directories):
        """A lookup that finds every listing touches it, as FileExists does."""
        if not all(d in self.dircache for d in directories):
            return False
        for directory in directories:
            self.dircache.move_to_end(directory)
        return True

    def scan(self, directory):
        """One scan, one announcement: a multipath's folders are scanned in
        path order (CVideoInfoScanner::Start keeps them in a std::set)."""
        self.scanned.append(directory)
        for folder in sorted(set(paths.folders_of(directory))):
            self._scan_one(folder)
        self.monitor.finished += 1

    def _scan_one(self, directory):
        if directory == native.NOWHERE or paths.parse(directory) is None:
            # A directory that is not there, or another source's, whose rows
            # are not modelled: nothing is walked.
            return
        self.scan_actor_thumbs.append(self.settings.get("videolibrary.actorthumbs"))
        location = paths.parse(directory)
        assert location is not None and location.library, directory
        library = location.library
        if location.content == "movies":
            root = paths.library_dir(self.key, library, "movies")
            if location.movie is None:
                self.cached.add(root)
                self._cache(root)
            elif root in self.cached:
                # The cached root lists files, never this folder: Kodi says
                # the folder does not exist and skips the scan.
                self.skipped.append(directory)
                return
            else:
                self._cache(directory)
        if location.content in ("movies", "musicvideos"):
            kind = "Movie" if location.content == "movies" else "MusicVideo"
            present = self.owned(kind)
            collections = self._collections() if kind == "Movie" else {}
            wanted = None
            if kind == "Movie" and location.movie:
                # A movie folder scanned by name imports its one movie, if
                # the folder carries a binding of its own (the root lists
                # every movie as a file, so a root scan needs none) and the
                # binding is not noupdate, which the scanner skips unless
                # told to scan everything.
                folder = paths.movie_dir(self.key, library, location.movie)
                wanted = (
                    [location.movie]
                    if folder in self.bindings and not self.noupdate.get(folder)
                    else []
                )
            for item_id, record in sorted(
                self.store.records(kind=kind, library=library).items()
            ):
                if wanted is not None and item_id not in wanted:
                    continue
                if item_id not in present:
                    row = self.imported(record, set_name=collections.get(item_id))
                    self.rows[kind][row[METHODS[kind][0]]] = row
                if kind == "Movie" and location.movie:
                    self._scan_movie_assets(record)
        elif location.series is None:
            shows = self.owned("Series")
            for series_id, record in sorted(
                self.store.records(kind="Series", library=library).items()
            ):
                row = shows.get(series_id)
                if row is None:
                    # Kodi finds a plugin folder's scraper only through the
                    # folder's own binding: the parent of a plugin path is
                    # the plugin root (URIUtils::GetParentPath).
                    if (
                        paths.show_dir(self.key, library, series_id)
                        not in self.bindings
                    ):
                        continue
                    row = self._import_show(record)
                self._import_episodes(row, library, series_id)
        else:
            # Kodi lists a directly scanned show folder itself, with no tag:
            # only a show that already exists gains episodes.
            self._cache(directory)
            row = self.owned("Series").get(location.series)
            if row is not None:
                self._import_episodes(row, library, location.series)

    def _scan_movie_assets(self, record):
        """A movie folder scanned by name. Each further version file, whose
        tag says it has versions (kontell/xbmc #8), is filed as a version of
        the movie. While "Ignore video extras" is on Kodi drops the extras
        folder from the listing. Otherwise it is read only when the folder's
        binding uses folder names and its directory cache knows the folder
        and the disc folders probed below it; failing either, the folder is
        a phantom disc and the extras are lost."""
        folder = paths.movie_dir(self.key, record.library, record.item_id)
        canonical = paths.playback_url(
            self.key, "Movie", record.library, record.item_id
        )
        owner = next(
            (
                r
                for r in self.rows["Movie"].values()
                if paths.without_source(r["file"]) == canonical
            ),
            None,
        )
        if owner is None:
            return
        filed = self.versions.setdefault(owner["movieid"], [])
        for source in metadata.version_sources(record.item)[1:]:
            url = paths.version_url(
                self.key, record.library, record.item_id, source["Id"]
            )
            if url != owner["file"] and url not in [u for u, _ in filed]:
                filed.append((url, metadata.version_label(source)))
        features = metadata.special_features(record.item)
        if not features:
            return
        extras = folder + paths.EXTRAS
        probes = {extras, extras + "VIDEO_TS/", extras + "BDMV/"}
        if self.settings.get("videolibrary.ignorevideoextras"):
            return
        if not self.dirnames.get(folder) or not self._in_cache(sorted(probes)):
            self.phantoms.append(folder)
            return
        self._cache(extras)
        self.extras[owner["movieid"]] = [paths.extra_name(f) for f in features]
        self.extra_files[owner["movieid"]] = [
            paths.extra_url(self.key, record.library, record.item_id, stem, f)
            for stem, f in paths.extra_stems(features)
        ]

    def clean(self, directory):
        """Kodi 23's clean of a directory: the add-on is asked whether each
        version and extra filed below it exists (provider.exists), and what
        it says has gone is removed (kontell/xbmc #1, #2, #10). Sets no movie
        links go too."""
        self.cleaned.append(directory)
        for movieid, row in self.rows["Movie"].items():
            if not row["file"].startswith(directory or ""):
                continue
            kept = []
            for url, label in self.versions.get(movieid, []):
                location = paths.parse(url)
                item_id = paths.parse_item(url)[1]
                query = parse_qs(urlsplit(url).query)
                source = (query.get(paths.PARAM_MEDIA_SOURCE) or [""])[0]
                if provider.exists(self.store, location, item_id, source):
                    kept.append((url, label))
            self.versions[movieid] = kept
            names, urls = [], []
            for name, url in zip(
                self.extras.get(movieid, []), self.extra_files.get(movieid, [])
            ):
                if provider.exists(self.store, paths.parse(url), "", ""):
                    names.append(name)
                    urls.append(url)
            if movieid in self.extras:
                self.extras[movieid] = names
                self.extra_files[movieid] = urls
        linked = {r.get("set") for r in self.rows["Movie"].values()}
        self.rows["BoxSet"] = {
            k: r for k, r in self.rows["BoxSet"].items() if r["title"] in linked
        }
        if self.monitor is not None:
            self.monitor.cleaned += 1

    def remove_content(self, path):
        before = {kind: set(self.rows[kind]) for kind in self.ANNOUNCED}
        self._remove_content(path)
        self.announce_gone(before)

    def _remove_content(self, path):
        # Kodi 23 deletes the sets the removal empties (kontell/xbmc #3).
        linked = {r.get("set") for r in self.rows["Movie"].values()}
        for kind in ("Movie", "MusicVideo", "Episode"):
            self.rows[kind] = {
                k: r
                for k, r in self.rows[kind].items()
                if not r["file"].startswith(path)
            }
        self._forget_assets()
        gone = [k for k, r in self.rows["Series"].items() if r["file"].startswith(path)]
        for tvshowid in gone:
            self._remove_show(tvshowid)
        emptied = linked - {r.get("set") for r in self.rows["Movie"].values()}
        self.rows["BoxSet"] = {
            k: r for k, r in self.rows["BoxSet"].items() if r["title"] not in emptied
        }
        self.bindings = {
            p: c for p, c in self.bindings.items() if not p.startswith(path)
        }

    def _forget_assets(self):
        """A movie's versions and extras go with its row."""
        for table in (self.extras, self.extra_files, self.versions):
            for movieid in [k for k in table if k not in self.rows["Movie"]]:
                del table[movieid]

    def _remove_show(self, tvshowid):
        self.rows["Series"].pop(tvshowid, None)
        for kind in ("Episode", "Season"):
            self.rows[kind] = {
                k: r
                for k, r in self.rows[kind].items()
                if r.get("tvshowid") != tvshowid
            }

    def _refresh(self, kind, kodi_id, episodes=False):
        old = self.rows[kind].pop(kodi_id)
        if kind != "Series" or episodes:
            # The refreshing job deletes the old row, announced, whatever
            # number the new one takes; a show only with its episodes.
            lost = getattr(self.monitor, "lost", None)
            if lost is not None:
                lost.add((kind, kodi_id))
        # Kodi refreshes from the listing at the row's own folder, whatever
        # ids another source's scan left on the row.
        uid = (old.get("uniqueid") or {}).get("kofin")
        item_id = uid.split(":")[1] if uid else paths.parse(old["file"]).series
        record = self.store.records(kind=kind, item_ids=[item_id]).get(item_id)
        if record is None:
            return
        if kind == "Series":
            if episodes:
                self._remove_show(kodi_id)
                row = self._import_show(record)
                self._import_episodes(row, record.library, item_id)
            else:
                # Kodi rewrites the show's own row in place and leaves its
                # seasons and episodes alone.
                seasons = [
                    r.item
                    for r in self.store.records(
                        kind="Season", parent_id=item_id
                    ).values()
                ]
                fresh = self.imported(record, seasons)
                fresh["tvshowid"] = kodi_id
                self.rows["Series"][kodi_id] = fresh
                # AddSeason only inserts: a season Kodi has keeps its row,
                # its name and its plot.
                for season in seasons:
                    if season.get("IndexNumber") is not None:
                        self._season_row(
                            kodi_id,
                            int(season["IndexNumber"]),
                            metadata.season_title(season),
                        )
            return
        row = self.imported(
            record,
            set_name=self._collections().get(item_id) if kind == "Movie" else None,
        )
        if kind == "Episode":
            row["tvshowid"] = old["tvshowid"]
            row["seasonid"] = old["seasonid"]
        self.rows[kind][row[METHODS[kind][0]]] = row

    # -- music -----------------------------------------------------------------

    def music_scan(self, directory):
        location = paths.parse(directory)
        if location is not None and location.hold:
            # The hold listing stays open until the pass releases it.
            self.holding = True
            return
        self.music_scanned.append(directory)
        self.path_cache = set()
        assert location is not None and location.content == "music", directory
        if location.walk:
            # A part of the pass's plan: the scanner goes into each of the
            # directories it lists.
            assert location.part is not None, directory
            missing = []
            for folder, _label in self.store.walk_part(
                location.library, location.part, paths.MUSIC_PART
            ):
                if folder.startswith(walk.MISSING):
                    folder = folder[len(walk.MISSING) :]
                    self.music_missing.append(folder)
                    missing += self._missing(location.library, folder)
                    continue
                self.music_folders.append(folder)
                self._scan_folder(location.library, folder)
            self._file(missing, {})
        elif location.folder is None:
            for folder in self._root_folders(location.library):
                self.music_folders.append(folder)
                self._scan_folder(location.library, folder)
        else:
            self.music_folders.append(location.folder)
            self._scan_folder(location.library, location.folder)
        self._cleanup_music()
        self.monitor.music_finished += 1

    def _root_folders(self, library):
        """What the provider's root listing shows: live folders and the
        folders of songs with a pending removal."""
        folders = set(self.store.folders("Audio", library))
        folders.update(
            e.parent_id
            for e in self.store.tombstones().values()
            if e.kind == "Audio" and e.library == library
        )
        return sorted(folders)

    def _listing(self, library, folder):
        """(url, tags) pairs the provider would hand the scanner."""
        directory = paths.music_dir(self.key, library, folder)
        if directory in self.listings:
            return self.listings[directory]
        album = None
        if not folder.startswith(paths.SINGLES):
            found = self.store.records(kind="MusicAlbum", item_ids=[folder])
            album = found[folder].item if folder in found else None
        rows = []
        for item_id, record in sorted(
            self.store.records(kind="Audio", library=library, parent_id=folder).items()
        ):
            rows.append(
                (
                    paths.song_url(
                        self.key,
                        library,
                        folder,
                        item_id,
                        paths.container_of(record.item),
                    ),
                    metadata.song_tags(record.item, album),
                )
            )
        return rows

    def _missing(self, library, folder):
        """The songs of a directory Kodi lacks, as a part lists them: nothing
        is filed under what is scanned, so nothing is removed, and each goes
        into the directory its URL names."""
        held = {row["file"] for row in self.songs.values()}
        listed = dict(self._listing(library, folder))
        entries = provider.missing_songs(self.store, self.key, library, folder, held)
        return [(url, listed[url]) for url, _, _ in entries]

    def _scan_folder(self, library, folder):
        directory = paths.music_dir(self.key, library, folder)
        # RemoveSongsFromPath deletes the path's own row, and AddPath gives
        # out a cached id whether or not its row is still there: every song
        # of a directory scanned after one was added to it would be filed
        # under a path that does not exist, in no listing.
        assert directory not in self.path_cache, "songs filed under a lost path"
        listed = self._listing(library, folder)
        # The provider records a listing it hands over.
        self.store.note_listed(library, folder)
        # RemoveSongsFromPath, exact: this directory's songs go, remembered
        # by file name for id and userdata reuse.
        previous = {
            row["file"]: row
            for row in self.songs.values()
            if row["file"].startswith(directory)
        }
        for row in list(previous.values()):
            del self.songs[row["songid"]]
        self._file(listed, previous)

    @staticmethod
    def _filing_order(listed):
        """FileItemsToAlbums: the scanner sorts a listing by label; songs
        with a MusicBrainz album id are filed in that order, album by album,
        and the others after them by album name, disc and track."""
        by_label = sorted(listed, key=lambda entry: entry[1]["title"].casefold())
        albums = {}
        loose = []
        for entry in by_label:
            mbid = entry[1]["musicbrainzalbumid"]
            (albums.setdefault(mbid, []) if mbid else loose).append(entry)
        loose.sort(key=lambda e: (e[1]["album"], e[1]["disc"], e[1]["track"]))
        return [entry for found in albums.values() for entry in found] + loose

    def _same_recording(self, url, tags, albumid):
        """The row AddSong takes a song with no id of its own for."""
        for row in self.songs.values():
            if (row["albumid"], row["disc"], row["track"]) != (
                albumid,
                tags["disc"],
                tags["track"],
            ) or row["musicbrainztrackid"] != tags["musicbrainztrackid"]:
                continue
            if tags["musicbrainztrackid"] or (
                row["title"] == tags["title"]
                and row["file"].rpartition("/")[2] == url.rpartition("/")[2]
            ):
                return row
        return None

    def _file(self, listed, previous):
        """AddAlbum and AddSong for a listing: a song of ``previous`` keeps
        its id, and is dropped when another has been given it meanwhile; any
        other takes the row of the same recording, or the id above the
        highest left in the table."""
        for url, tags in self._filing_order(listed):
            old = previous.get(url)
            directory = url.rpartition("/")[0] + "/"
            album = self._album_row(tags, directory)
            self.path_cache.add(directory)
            taken = None
            if old is None:
                taken = self._same_recording(url, tags, album["albumid"])
                songid = taken["songid"] if taken else max(self.songs, default=0) + 1
            elif old["songid"] in self.songs:
                self.dropped.append(url)
                continue
            else:
                songid = old["songid"]
            row = {
                "songid": songid,
                "file": url,
                "label": tags["title"],
                "title": tags["title"],
                "albumid": album["albumid"],
                "album": tags["album"],
                "artist": list(tags["artist"]),
                "albumartist": list(tags["albumartist"]),
                "genre": list(tags["genre"]),
                "track": tags["track"],
                "disc": tags["disc"],
                "duration": tags["duration"],
                "year": tags["year"],
                "musicbrainztrackid": tags["musicbrainztrackid"],
                # CSong zeroes a new song's play count; a rescan keeps the
                # database's.
                "playcount": old["playcount"] if old else 0,
                "lastplayed": old["lastplayed"] if old else "",
                "userrating": old["userrating"] if old else 0,
            }
            self.songs[songid] = row
            for name in tags["artist"] or tags["albumartist"]:
                self._artist_row(name)
            for name in tags["albumartist"]:
                self._artist_row(name)

    def _album_row(self, tags, directory):
        """Kodi matches an album by MusicBrainz id, else title and album
        artist; the first directory to add it sets its path."""
        key = (
            tags["musicbrainzalbumid"] or None,
            tags["album"].casefold(),
            tuple(n.casefold() for n in tags["albumartist"]),
        )
        for row in self.albums.values():
            if row["_key"] == key or (key[0] and row["_key"][0] == key[0]):
                return row
        row = {
            "albumid": self._id(),
            "label": tags["album"],
            "title": tags["album"],
            "artist": list(tags["albumartist"]),
            "art": {},
            "description": "",
            "_key": key,
            "_path": directory,
        }
        self.albums[row["albumid"]] = row
        return row

    def _artist_row(self, name):
        key = name.casefold()
        for row in self.artists.values():
            if row["artist"].casefold() == key:
                return row
        row = {
            "artistid": self._id(),
            "artist": name,
            "label": name,
            "art": {},
            "description": "",
        }
        self.artists[row["artistid"]] = row
        return row

    def _cleanup_music(self):
        """CleanupOrphanedItems: albums without songs, artists without either."""
        used_albums = {row["albumid"] for row in self.songs.values()}
        self.albums = {k: r for k, r in self.albums.items() if k in used_albums}
        credited = set()
        for row in self.songs.values():
            credited.update(n.casefold() for n in row["artist"])
            credited.update(n.casefold() for n in row["albumartist"])
        self.artists = {
            k: r for k, r in self.artists.items() if r["artist"].casefold() in credited
        }

    def _music_rows(self, kind, params):
        rows = {
            "Audio": list(self.songs.values()),
            "MusicAlbum": list(self.albums.values()),
            "MusicArtist": list(self.artists.values()),
        }[kind]
        if "filter" in params:
            rule = params["filter"]
            named = [
                part
                for part in rule.get("and", ())
                if part.get("field") == "artist" and part.get("operator") == "is"
            ]
            if named:
                # Kodi's "is" is SQL LIKE: ASCII case folds, nothing else.
                rule = {"and": [part for part in rule["and"] if part not in named]}
                rows = [
                    r
                    for r in rows
                    if all(_like(r["artist"]) == _like(part["value"]) for part in named)
                ]
            if kind == "Audio" and "albumid" in rule:
                rows = [r for r in rows if r["albumid"] == rule["albumid"]]
            elif kind == "Audio":
                rows = [r for r in rows if filed_under(r["file"], rule)]
            else:
                albums = {
                    r["albumid"]
                    for r in self.songs.values()
                    if filed_under(r["file"], rule)
                }
                if kind == "MusicAlbum":
                    rows = [r for r in rows if r["albumid"] in albums]
                else:
                    names = set()
                    for song in self.songs.values():
                        if filed_under(song["file"], rule):
                            names.update(n.casefold() for n in song["artist"])
                            names.update(n.casefold() for n in song["albumartist"])
                    rows = [r for r in rows if r["artist"].casefold() in names]
        if (params.get("sort") or {}).get("method") == "file":
            rows = sorted(rows, key=lambda r: r["file"])
        limits = params.get("limits") or {}
        start = limits.get("start", 0)
        # The audio library reads an end of 0 as no limit, where the video
        # library answers it with no row at all.
        end = limits.get("end", 0)
        page = rows[start:end] if end > 0 else rows[start:]
        return page, len(rows)

    def _music_properties(self, row, params):
        wanted = set(params.get("properties") or []) | {"label"}
        return {
            k: copy.deepcopy(v)
            for k, v in row.items()
            if k in wanted or k.endswith("id") and not k.startswith("_")
        }

    def music_rpc(self, method, params):
        if method == "AudioLibrary.Scan":
            self.music_scan(params["directory"])
            return "OK"
        match = re.fullmatch(
            r"AudioLibrary\.(Get|Set)(Songs?|Albums?|Artists?)(Details)?", method
        )
        if not match:
            raise RuntimeError("Kodi refused " + method)
        verb, noun, details = match.groups()
        kind = {"Song": "Audio", "Album": "MusicAlbum", "Artist": "MusicArtist"}[
            noun.rstrip("s")
        ]
        id_param, result_key, list_key = METHODS[kind]
        if verb == "Get" and not details:
            page, total = self._music_rows(kind, params)
            return {
                list_key: [self._music_properties(r, params) for r in page],
                "limits": {"start": 0, "end": len(page), "total": total},
            }
        table = {
            "Audio": self.songs,
            "MusicAlbum": self.albums,
            "MusicArtist": self.artists,
        }[kind]
        kodi_id = params[id_param]
        if kodi_id not in table:
            raise RuntimeError("Kodi refused " + method)
        if verb == "Get":
            return {result_key: self._music_properties(table[kodi_id], params)}
        if not self.accept_without_apply:
            row = table[kodi_id]
            values = {k: v for k, v in params.items() if k != id_param}
            if isinstance(values.get("art"), dict):
                merged = dict(row.get("art") or {})
                for name, value in values["art"].items():
                    if value is None:
                        merged.pop(name, None)
                    else:
                        merged[name] = value
                values["art"] = merged
            if kind == "Audio" and not values.get("lastplayed"):
                # Kodi loads the song first and an empty date leaves the
                # one it has standing (CDateTime::SetFromDBDateTime), which
                # UpdateSong then writes back: a stamp is never cleared.
                values.pop("lastplayed", None)
            row.update(copy.deepcopy(values))
        return "OK"

    # -- the JSON-RPC surface ------------------------------------------------------------

    def batch(self, requests):
        results = []
        for method, params in requests:
            try:
                results.append(self.rpc(method, params))
            except RuntimeError as error:
                results.append(error)
        return results

    @staticmethod
    def _without_gated(kind, row, features):
        """A row as a Kodi without a feature reads it back: the field it has
        no column for is not there."""
        row = copy.deepcopy(row)
        for field, feature in FEATURE_FIELDS.get(kind, {}).items():
            if feature not in features:
                row.pop(field, None)
        return row

    ANNOUNCED = ("Movie", "Series", "Episode", "MusicVideo")

    def rpc(self, method, params=None):
        """Kodi announces every movie, show, episode and music video row it
        deletes (VideoLibrary.OnRemove), whatever deletes it."""
        before = {kind: set(self.rows[kind]) for kind in self.ANNOUNCED}
        try:
            return self._rpc(method, params)
        finally:
            self.announce_gone(before)

    def announce_gone(self, before):
        lost = getattr(self.monitor, "lost", None)
        if lost is None:
            return
        for kind, ids in before.items():
            lost.update((kind, kodi_id) for kodi_id in ids - set(self.rows[kind]))

    def _rpc(self, method, params=None):
        params = params or {}
        self.calls.append((method, copy.deepcopy(params)))
        if method == self.fail:
            raise RuntimeError("injected native failure")
        match = re.fullmatch(
            r"(Video|Audio)Library\.(Get|Set|Refresh|Remove)(\w+?)(Details)?", method
        )
        if method == "VideoLibrary.SetSourceContent":
            if params["content"] != "none":
                self.recursive[params["path"]] = bool(params.get("scanrecursive"))
                self.dirnames[params["path"]] = bool(params.get("usedirectorynames"))
                self.noupdate[params["path"]] = bool(params.get("noupdate"))
            if params["content"] == "none":
                if (
                    params.get("clearmode") == "remove"
                    and not self.accept_without_apply
                ):
                    self.remove_content(params["path"])
                self.bindings.pop(params["path"], None)
                self.dirnames.pop(params["path"], None)
                self.noupdate.pop(params["path"], None)
            else:
                self.bindings[params["path"]] = params["content"]
            return "OK"
        if method == "Settings.GetSettingValue":
            return {"value": self.settings.get(params["setting"])}
        if method == "Settings.SetSettingValue":
            self.settings[params["setting"]] = params["value"]
            return True
        if method == "Files.GetDirectory":
            directory, _, query = params["directory"].partition("?")
            if query == paths.FORGET + "=1":
                # Kodi drops the entry, asks the provider, and is refused.
                self.cached.discard(directory)
                self.dircache.pop(directory, None)
                self.forgotten.append(directory)
                raise RuntimeError("Kodi refused " + method)
            self.listed.append(params["directory"])
            self._cache(params["directory"])
            return {"files": [], "limits": {"total": 0}}
        if method == "Files.GetSources":
            return {"sources": list(self.sources)}
        if method == "Files.GetFileDetails":
            # GetMovieId: a movie's own file, or one of its version files.
            for row in self.rows["Movie"].values():
                if params["file"] in [row["file"]] + list(row.get("versions") or []):
                    return {
                        "filedetails": {
                            "file": params["file"],
                            "id": row["movieid"],
                            "type": "movie",
                        }
                    }
            return {"filedetails": {"file": params["file"], "label": ""}}
        if method == "VideoLibrary.Scan":
            self.scan(params["directory"])
            return "OK"
        if method == "AudioLibrary.Scan":
            return self.music_rpc(method, params)
        if method == "VideoLibrary.Clean":
            self.clean(params.get("directory", ""))
            return "OK"
        if not match:
            raise RuntimeError("Kodi refused " + method)
        library, verb, noun, details = match.groups()
        if library == "Audio":
            return self.music_rpc(method, params)
        kind = KIND_BY_NOUN.get(noun)
        if kind is None:
            raise RuntimeError("Kodi refused " + method)
        # What a Kodi without a feature refuses: a property its field enum
        # does not name ("Invalid params", the whole readback), and a setter
        # parameter it does not take.
        features = capabilities.features()
        for field, feature in FEATURE_FIELDS.get(kind, {}).items():
            if feature in features:
                continue
            if verb == "Get" and field in (params.get("properties") or []):
                raise RuntimeError(
                    "Kodi refused %s: unknown property %s" % (method, field)
                )
            if verb == "Set" and field in params:
                raise RuntimeError(
                    "Kodi refused %s: unknown parameter %s" % (method, field)
                )
        id_param, result_key, list_key = METHODS[kind]
        if verb == "Get" and not details:
            rows = list(self.rows[kind].values())
            if kind == "BoxSet":
                # GetSetsByWhere groups movie_view by set: a set no movie
                # links is not listed, even though its row still exists.
                linked = {r.get("set") for r in self.rows["Movie"].values()}
                rows = [r for r in rows if r["title"] in linked]
            if kind == "Season":
                # season_view joins episodes: an empty season is invisible.
                rows = [
                    r
                    for r in rows
                    if any(
                        e.get("tvshowid") == r["tvshowid"]
                        and e.get("season") == r["season"]
                        for e in self.rows["Episode"].values()
                    )
                ]
            rule = params.get("filter") or {}
            if rule.get("field") == "set":
                rows = [r for r in rows if r.get("set") == rule["value"]]
            elif "filter" in params:
                rows = [r for r in rows if filed_under(r["file"], params["filter"])]
            if "tvshowid" in params:
                rows = [r for r in rows if r.get("tvshowid") == params["tvshowid"]]
            rows = [self._without_gated(kind, r, features) for r in rows]
            return {list_key: rows, "limits": {"total": len(rows)}}
        kodi_id = params[id_param]
        if kodi_id not in self.rows[kind]:
            raise RuntimeError("Kodi refused " + method)
        if verb == "Get":
            if kind == "BoxSet" and self.rows[kind][kodi_id]["title"] not in {
                r.get("set") for r in self.rows["Movie"].values()
            }:
                # GetSetInfo reads through GetSetsByWhere, which groups
                # movie_view: a set no movie files is "Not found".
                raise RuntimeError("Kodi refused " + method)
            return {
                result_key: self._without_gated(
                    kind, self.rows[kind][kodi_id], features
                )
            }
        if verb == "Set":
            if not self.accept_without_apply:
                row = self.rows[kind][kodi_id]
                values = {k: v for k, v in params.items() if k != id_param}
                for field in ("art", "ratings", "uniqueid"):
                    if isinstance(values.get(field), dict):
                        merged = dict(row.get(field) or {})
                        for name, value in values[field].items():
                            if value is None:
                                merged.pop(name, None)
                            else:
                                merged[name] = value
                        values[field] = merged
                if kind in RELEASED:
                    values.update(release(row, values))
                if kind == "Movie" and values.get("set"):
                    self._set_row(values["set"])
                if kind == "Season" and values.get("title") == "":
                    values["title"] = "Season %d" % row["season"]
                if kind == "Season" and values.get("plot") == "":
                    # SetDetailsForSeason writes no empty plot.
                    values.pop("plot")
                row.update(copy.deepcopy(values))
            return "OK"
        if verb == "Refresh":
            self._refresh(kind, kodi_id, params.get("refreshepisodes", False))
            return "OK"
        if verb == "Remove":
            if not self.accept_without_apply:
                if kind == "Series":
                    self._remove_show(kodi_id)
                else:
                    del self.rows[kind][kodi_id]
                    self._forget_assets()
            return "OK"
        raise RuntimeError("Kodi refused " + method)


KIND_BY_NOUN = {
    "Movies": "Movie",
    "Movie": "Movie",
    "TVShows": "Series",
    "TVShow": "Series",
    "Seasons": "Season",
    "Season": "Season",
    "Episodes": "Episode",
    "Episode": "Episode",
    "MusicVideos": "MusicVideo",
    "MusicVideo": "MusicVideo",
    "MovieSets": "BoxSet",
    "MovieSet": "BoxSet",
}
# kind -> (id parameter, details key, list key)
METHODS = {
    "Movie": ("movieid", "moviedetails", "movies"),
    "Series": ("tvshowid", "tvshowdetails", "tvshows"),
    "Season": ("seasonid", "seasondetails", "seasons"),
    "Episode": ("episodeid", "episodedetails", "episodes"),
    "MusicVideo": ("musicvideoid", "musicvideodetails", "musicvideos"),
    "BoxSet": ("setid", "setdetails", "sets"),
    "Audio": ("songid", "songdetails", "songs"),
    "MusicAlbum": ("albumid", "albumdetails", "albums"),
    "MusicArtist": ("artistid", "artistdetails", "artists"),
}


def song_id_of(url):
    """The Jellyfin id a fake song row's URL carries."""
    return paths.parse_item(url)[1]
