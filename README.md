# Simple Cache (script.module.simplecache)

A file and memory cache that Kodi add-ons share. Fork of [sualfred/script.module.simplecache](https://github.com/sualfred/script.module.simplecache) 2.0.2, licensed Apache 2.0.

**Current version:** `3.0.2`

## Install

In Kodi, switch **Unknown sources** on first.

**From the repository (recommended):**

1. Download [repository.simplecache-1.0.0.zip](https://raw.githubusercontent.com/minhgi/script.module.simplecache/main/repository.simplecache-1.0.0.zip) and use **Add-ons → Install from zip file**.
2. Open **Add-ons → Install from repository → Simple Cache Repository → Program add-ons → Simple Cache Module** and choose **Install**.

If Simple Cache is already installed from somewhere else, choose **Versions** there instead and pick the version from **Simple Cache Repository**.

**Without the repository:** download [script.module.simplecache-3.0.2.zip](https://raw.githubusercontent.com/minhgi/script.module.simplecache/main/repo/zips/script.module.simplecache/script.module.simplecache-3.0.2.zip) and use **Add-ons → Install from zip file**.

Simple Cache also shows in your Program add-ons list. Opening it only shows its version: there are no settings. Other add-ons use it in the background. A higher official version would replace this build.

## Changes

3.0.2:

- Listed under Program add-ons, so it can be installed from the repository. The cache itself is unchanged.

3.0.1:

- Preload now picks up items that are read once a day, also when Kodi restarts daily. In 3.0.0 it never did.
- Preload ranks items by how often and how recently they were read.
- An item's read is noted at most once every 7 days while Kodi keeps running, so short add-on calls are faster.

3.0.0 changes `lib/simplecache.py` and the version number, compared with 2.0.2:

- Fixes crashes and hangs on close, on a busy or unopenable database and on failed cleanups. The database is deleted only when it is really damaged.
- Database connections are reused, WAL mode is on, saves are written in the background and popular items are preloaded once per Kodi session.
- The cache size follows use: items not read or saved for 30 days are removed, and the database is capped at 1% of free space (20 to 200 MB). `pvr_artwork.*` items are never removed by these two rules.

Usage for add-on developers is in the [add-on's README](repo/script.module.simplecache/README.md).

## Repo structure

```
repo/script.module.simplecache/   # add-on source
repo/repository.simplecache/       # repository add-on
repo/zips/                        # installable zip, addons.xml and its md5
_repo_generator.py                # builds the zips folder
```

## Releasing a new version

1. Edit files in `repo/script.module.simplecache/` and bump `version` in `addon.xml`.
2. Run `python _repo_generator.py` in the root folder.
3. Commit and push to `main`.
