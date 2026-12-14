[![License: GPL-3.0-only](https://img.shields.io/badge/License-GPL%20v3-blue.svg)](LICENSE.txt)

# Kofin for Jellyfin

Kodi video & music addon for Jellyfin. Browse Jellyfin libraries through the add-on or sync selected libraries into Kodi's own library, so Jellyfin content appears as a Kodi library.

A thin plugin over a background service that syncs, listens on the server's websocket and drives playback. Library sync (optional) goes through Kodi's own scanner and JSON-RPC: Kofin never opens Kodi's database files, and synced libraries can share Kodi's library with your local media ([Kofin and Local Libraries](https://github.com/kontell/plugin.video.kofin/wiki/Kofin-and-Local-Libraries)).

For Jellyfin Live TV, see the companion [Kofin PVR](https://github.com/kontell/pvr.kofin) addon.

Requires: Kodi 22 "Piers" and Jellyfin 10.11 or later. Kodi 23 builds from [kontell/xbmc](https://github.com/kontell/xbmc/releases) carry changes not yet in Kodi itself, that make syncing faster and add the features marked † below. [Kodi versions](https://github.com/kontell/plugin.video.kofin/wiki/Kodi-versions) says what each Kodi gets.

## Features

- Hands-off, resumable & robust [sync](docs/benchmark-report.md)
- Downloads (including transcoding)
- SyncPlay, watch in sync with other Jellyfin clients, with fine sync between commands †
- Integrated media segment skipping and play next episode prompt
- Access movie special features/ extras
- Multi-version movies as Kodi video versions † (otherwise the default version is synced)
- Flexible playback methods, direct play, remux or transcode. Choose supported HDR formats & max resolution
- Jellyfin chapter images in Kodi's chapter list †
- Sync playlists
- Transcode music
- Jellyfin song lyrics via companion add-on
- Edit Jellyfin user audio and subtitle preferences
- Who's watching? - toggle additional users onto the session for multi-user watch state (persistent after restart)

## Installation

Install from the official Kodi add-on repository for Piers.

For Omega, install a legacy version - which writes directly to the Kodi databases - from the [kontell](https://github.com/kontell/repository.kontell) repo. 

### Configuration

- After install the addon appears under Add-ons -> Video add-ons -> Kofin.
- From settings enter your server address and log in.
- Libraries can now be browsed in a similar manner to typical Kodi add-ons.
- To sync libraries into the local Kodi library:
    - From settings go to the Library tab, choose which server libraries to mirror and the background service syncs them into Kodi's library.
- See [wiki](https://github.com/kontell/plugin.video.kofin/wiki) for further details.

## Companion server plugins

- For improved syncing performance install the [KofinSyncQueue](https://github.com/kontell/plugin.video.kofin/wiki/Companion-server-plugins) server plugin. it gives the add-on a typed change feed so catch-up only touches what actually changed. Without it Kofin still works, using the official KodiSyncQueue plugin or real-time websocket updates.

- For improved syncplay install the [SyncPlay V2](https://github.com/kontell/plugin.video.kofin/wiki/Companion-server-plugins) server plugin.

## Uninstalling Kofin

Untick every library (Settings -> Library -> `Select libraries to sync`) so they leave Kodi's library, log out (Settings -> Account), then uninstall the add-on and accept Kodi's offer to delete the add-on data. Do it in each profile that synced.
