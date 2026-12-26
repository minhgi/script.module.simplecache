#!/usr/bin/python
# -*- coding: utf-8 -*-

'''provides a simple stateless caching system for Kodi addons and plugins'''

import sys
import xbmcvfs
import xbmcgui
import xbmc
import xbmcaddon
import datetime
import time
import sqlite3
import json
import os
import shutil
import atexit
import threading
from functools import reduce

ADDON_ID = "script.module.simplecache"

# fixed settings; no user switch
OPTIONS = {"reuse": True, "wal": True, "lazy_write": True, "size_min_mb": 20, "size_max_mb": 200, "preload": True}
# never removed to make room: these hold artwork the user may have picked by hand
KEEP_PREFIXES = ("pvr_artwork.",)
DAY = 86400
UNUSED_DAYS = 30  # not read or saved for this long: removed at cleanup
RECORD_DAYS = 7  # a read is noted for the database at most this often per item and Kodi session
CLOCK_FLOOR = 1798070400  # 2026-12-24: an earlier clock is not set yet (boxes without a battery clock)
CLEAN_PROP = "simplecache.clean.lastexecuted"
WRITE_SQL = "INSERT OR REPLACE INTO simplecache( id, expires, data, checksum) VALUES (?, ?, ?, ?)"
USED_SQL = ("INSERT INTO simplecache_usage(id, hits, last_used) VALUES (?, ?, ?) ON CONFLICT(id) DO UPDATE "
            "SET hits = hits + excluded.hits, last_used = MAX(last_used, excluded.last_used)")


def _log(msg, loglevel=xbmc.LOGWARNING):
    xbmc.log("Skin Helper Simplecache --> %s" % msg, level=loglevel)


def _is_corrupt(error):
    '''locked, cannot open and IO errors are OperationalError; only real damage is a plain DatabaseError'''
    return type(error) is sqlite3.DatabaseError


class _Rows(list):
    def fetchall(self):
        return list(self)

    def fetchone(self):
        return self[0] if self else None


class _Store(object):
    '''connections, waiting saves and hit counts, shared by all instances in this interpreter

    lock order: a connection lock (self.locks) may be followed by self.cv, never the reverse'''

    def __init__(self):
        self.cv = threading.Condition(threading.RLock())
        self.locks = {False: threading.RLock(), True: threading.RLock()}  # read, write
        self.open_lock = threading.RLock()  # one side at a time may repair a damaged file
        self.conns = {False: None, True: None}
        self.seen = {False: None, True: None}
        self.pending, self.pending_size, self.hits = {}, 0, {}
        self.users, self.thread, self.owner, self.path = 0, None, None, None
        self.options = dict(OPTIONS)
        self.retry_at, self.locked, self.started = 0, False, time.monotonic()
        self.due, self.due_at = False, 0

    def setup(self):
        if self.path:
            return
        addon = xbmcaddon.Addon(ADDON_ID)
        folder = addon.getAddonInfo('profile')
        del addon
        if not xbmcvfs.exists(folder):
            xbmcvfs.mkdirs(folder)
        self.path = xbmcvfs.translatePath("%s/simplecache.db" % folder)

    def _file_id(self):
        try:
            info = os.stat(self.path)
            return (info.st_dev, info.st_ino)
        except OSError:
            return None

    def connection(self, write):
        '''caller holds self.locks[write]'''
        self.setup()
        now = time.monotonic()
        if now < self.retry_at:
            return None
        conn, seen = self.conns[write], self.seen[write]
        if conn is not None and self.options["reuse"]:
            if now - seen[0] < 2:
                return conn
            if self._file_id() == seen[1]:
                self.seen[write] = (now, seen[1])
                return conn
        self._close_one(write)  # reuse off, or the file was deleted or replaced
        with self.open_lock:
            conn = self.conns[write] = self._open()
        self.seen[write] = (now, self._file_id())
        return conn

    def _close_one(self, write):
        conn, self.conns[write] = self.conns[write], None
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    def close_connections(self):
        for write in (False, True):
            if self.locks[write].acquire(timeout=1):
                try:
                    self._close_one(write)
                finally:
                    self.locks[write].release()

    def _open(self):
        for attempt in (0, 1):
            conn = None
            try:
                conn = sqlite3.connect(self.path, timeout=5, isolation_level=None, check_same_thread=False)
                conn.execute("CREATE TABLE IF NOT EXISTS simplecache("
                             "id TEXT UNIQUE, expires INTEGER, data TEXT, checksum INTEGER)")
                conn.execute("CREATE TABLE IF NOT EXISTS simplecache_usage("
                             "id TEXT PRIMARY KEY, hits INTEGER, last_used INTEGER)")
                try:  # switching needs a moment alone; if refused, stay in the current mode
                    mode = conn.execute("PRAGMA journal_mode=%s"
                                        % ("WAL" if self.options["wal"] else "DELETE")).fetchone()[0]
                    if mode == "wal":
                        conn.execute("PRAGMA synchronous=NORMAL")
                        conn.execute("PRAGMA journal_size_limit=1048576")
                except sqlite3.OperationalError:
                    pass
                conn.execute("SELECT id FROM simplecache LIMIT 1").fetchone()
                self.locked = False
                return conn
            except Exception as error:
                if conn is not None:
                    conn.close()
                if attempt or not _is_corrupt(error) or not self._discard():
                    _log("Exception while initializing _database: %s" % error)
                    self.locked = "locked" in str(error)
                    self.retry_at = time.monotonic() + (5 if self.locked else 60)
                    return None
        return None

    def _discard(self):
        '''delete a damaged database; leave -wal/-shm alone if the database itself cannot be removed'''
        try:
            os.remove(self.path)
        except FileNotFoundError:
            pass
        except OSError:
            return False
        for ext in ("-wal", "-shm"):
            try:
                os.remove(self.path + ext)
            except OSError:
                pass
        return True

    def put(self, key, row):
        with self.cv:
            old = self.pending.get(key)
            self.pending_size += len(row[1]) - (len(old[1]) if old else 0)
            self.pending[key] = row
            inline = not self.options["lazy_write"] or self.pending_size > 8000000
            if not inline and self.thread is not None:
                self.cv.notify_all()  # it may be in its idle wait
            elif not inline:
                self.thread = threading.Thread(target=self._loop, name="simplecache-save")  # non-daemon
                try:
                    self.thread.start()
                except RuntimeError:
                    self.thread, inline = None, True
        if inline:
            self.drain()

    def used(self, key, first_today):
        '''count a read; False if there is no room to remember it'''
        with self.cv:
            if key not in self.hits and len(self.hits) >= 2000:
                return False
            self.hits[key] = self.hits.get(key, 0) + 1
            now = time.monotonic()
            if first_today and not self.due:
                self.due, self.due_at = True, now
            if self.due and (now - self.due_at > 60 or len(self.hits) >= 1000):
                try:  # a long-lived service does not wait for its end
                    threading.Thread(target=self.drain, args=(True,), name="simplecache-used").start()
                    self.due = False
                except RuntimeError:
                    pass
        return True

    def reads_to_write(self):
        return bool(self.hits) and (self.due or time.monotonic() - self.started > 60)

    def _loop(self):
        while True:
            with self.cv:
                if not self.pending:
                    self.cv.wait(0.02)
                if not self.pending:
                    self.thread = None
                    idle = self.users <= 0
                    self.cv.notify_all()
                    break
            self.drain()
        if idle:
            self.close_connections()

    def drain(self, hits_too=False, timeout=-1):
        '''write what is waiting; the batch is copied inside the write lock so an old value cannot win'''
        if self.owner is threading.current_thread():
            return
        if not self.locks[True].acquire(timeout=timeout):
            return
        try:
            self.owner = threading.current_thread()
            with self.cv:
                batch = dict(self.pending)
                if not batch and not (hits_too and self.hits):
                    return
                hits, self.hits = self.hits, {}
                self.due = False
            try:
                self._save(batch, hits)
            except Exception as error:
                with self.cv:  # the reads are kept for the next try
                    for key, count in hits.items():
                        if key in self.hits or len(self.hits) < 2000:
                            self.hits[key] = self.hits.get(key, 0) + count
                    self.due, self.due_at = bool(self.hits), time.monotonic()
                if batch:
                    _log("_database ERROR ! -- %s (%s save(s) dropped)" % (error, len(batch)))
                else:
                    _log("reads not recorded yet: %s" % error, xbmc.LOGDEBUG)
            with self.cv:
                for key, row in batch.items():
                    if self.pending.get(key) is row:
                        del self.pending[key]
                        self.pending_size -= len(row[1])
                self.cv.notify_all()
        finally:
            self.owner = None
            self.locks[True].release()

    def _save(self, batch, hits):
        last = "database unavailable"
        # noting reads must not hold up a script: one try, short wait
        for attempt in range(3 if batch else 1):
            if attempt:
                if xbmc.Monitor().abortRequested():
                    break
                time.sleep(0.5)
                if self.locked:
                    self.retry_at = 0
            conn = self.connection(True)
            if conn is None:
                continue
            now = int(time.time())
            try:
                if not batch:
                    conn.execute("PRAGMA busy_timeout=250")
                conn.execute("BEGIN IMMEDIATE")
                conn.executemany(WRITE_SQL, [(key,) + row for key, row in batch.items()])
                conn.executemany(USED_SQL, [(key, hits.get(key, 0), now) for key in set(batch) | set(hits)])
                conn.execute("COMMIT")
            except sqlite3.Error as error:
                last = error
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                if _is_corrupt(error):
                    self._close_one(True)  # the next open repairs it
                    break
                if "locked" not in str(error):
                    break
                continue
            finally:
                if not batch and self.conns[True] is conn:
                    conn.execute("PRAGMA busy_timeout=5000")
            if batch:
                try:
                    self.enforce_limit(conn)
                except sqlite3.Error as error:
                    _log("size limit not applied: %s" % error)
            return
        raise sqlite3.OperationalError(str(last))

    def ceiling(self, own_size):
        '''only a safety stop: 1% of the free space, the cache's own size counted as free'''
        try:
            room = (shutil.disk_usage(os.path.dirname(self.path)).free + own_size) // 100
        except Exception:
            room = 50 * 1048576
        return int(min(max(room, self.options["size_min_mb"] * 1048576), self.options["size_max_mb"] * 1048576))

    def enforce_limit(self, conn):
        def pages():
            return [conn.execute("PRAGMA %s" % name).fetchone()[0]
                    for name in ("page_count", "freelist_count", "page_size")]

        count, free, size = pages()
        if count * size <= self.options["size_min_mb"] * 1048576:
            return
        limit = self.ceiling(count * size)
        if count * size <= limit:
            return
        if free * 20 >= count:
            self.compact(conn, force=True)
            count, free, size = pages()
            if count * size <= limit:
                return
        used = (count - free) * size
        victims = []
        for key, length in conn.execute("SELECT id, length(data) FROM simplecache WHERE expires < ?",
                                        (int(time.time()),)).fetchall():
            victims.append(key)
            used -= length + 200
        gone = set(victims)
        for key, length in conn.execute(
                "SELECT s.id, length(s.data) FROM simplecache s LEFT JOIN simplecache_usage u ON u.id = s.id "
                "ORDER BY COALESCE(u.last_used, 0), COALESCE(u.hits, 0), s.expires").fetchall():
            if used <= limit * 0.8:
                break
            if key in gone or key.startswith(KEEP_PREFIXES):
                continue
            victims.append(key)
            used -= length + 200
        if not victims:
            return
        conn.execute("BEGIN IMMEDIATE")
        conn.executemany("DELETE FROM simplecache WHERE id = ?", [(key,) for key in victims])
        conn.executemany("DELETE FROM simplecache_usage WHERE id = ?", [(key,) for key in victims])
        conn.execute("COMMIT")
        window = xbmcgui.Window(10000)
        for key in victims:
            window.clearProperty(key)
        del window
        self.compact(conn, force=True)
        _log("size limit: removed %s item(s)" % len(victims), xbmc.LOGINFO)

    def compact(self, conn, force=False):
        try:
            count = conn.execute("PRAGMA page_count").fetchone()[0]
            free = conn.execute("PRAGMA freelist_count").fetchone()[0]
            if force or (free and free * 5 >= count):
                conn.execute("VACUUM")
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        except sqlite3.Error as error:
            _log("compact skipped: %s" % error)

    def clean(self, stop, interval, force=False):
        '''remove expired items and items unused for 30 days, then give the space back'''
        try:
            self.drain(hits_too=True)
            with self.locks[True]:
                now = int(time.time())
                conn = None if stop() or now < CLOCK_FLOOR else self.connection(True)
                if conn is not None and not force:  # not due: take no write lock
                    last = conn.execute("PRAGMA user_version").fetchone()[0] * 60
                    if abs(now - last) < int(interval):
                        xbmcgui.Window(10000).setProperty(CLEAN_PROP, repr(datetime.datetime.fromtimestamp(last)))
                        conn = None
                if conn is not None:
                    self.owner = threading.current_thread()  # a close() run by the garbage collector must not save here
                    try:
                        last, expired, idle = self._remove_old(conn, now, int(interval), force)
                        window = xbmcgui.Window(10000)
                        window.setProperty(CLEAN_PROP, repr(datetime.datetime.fromtimestamp(last)))
                        for key in expired:
                            value = window.getProperty(key)
                            if value and SimpleCache._expired(value, now):
                                window.clearProperty(key)
                        for key in idle:
                            window.clearProperty(key)
                        del window
                        if expired or idle:
                            _log("cleanup: removed %s expired and %s unused item(s)"
                                 % (len(expired), len(idle)), xbmc.LOGINFO)
                        if not stop():
                            self.compact(conn)
                            self.enforce_limit(conn)
                    finally:
                        self.owner = None
        except Exception as error:
            _log("cleanup skipped: %s" % error)
        with self.cv:
            leave = self.users <= 0
        if leave:
            self.close_connections()

    def _remove_old(self, conn, now, interval, force):
        '''one transaction, so two processes cannot both clean; returns (time of last clean, expired, unused)'''
        expired, idle = [], []
        conn.execute("BEGIN IMMEDIATE")
        try:
            last = conn.execute("PRAGMA user_version").fetchone()[0] * 60
            gap = now - last
            if not force and abs(gap) < interval:
                conn.execute("ROLLBACK")
                return last, expired, idle
            # an item without a usage record starts its 30 days now
            conn.execute("INSERT OR IGNORE INTO simplecache_usage SELECT id, 0, ? FROM simplecache "
                         "WHERE id IS NOT NULL", (now,))
            jumped = last and (gap < 0 or gap > 7 * DAY)
            if not last:  # first run of this version: earlier reads were not recorded reliably
                conn.execute("UPDATE simplecache_usage SET last_used = ?", (now,))
            elif jumped:  # device was off, or its clock moved: that time does not count, nothing is removed yet
                conn.execute("UPDATE simplecache_usage SET last_used = last_used + ?", (max(gap - DAY, 0),))
            conn.execute("UPDATE simplecache_usage SET last_used = ? WHERE last_used > ?", (now, now))
            if not jumped:
                expired = [row[0] for row in conn.execute(
                    "SELECT id FROM simplecache WHERE expires < ? AND id IS NOT NULL", (now,))]
                idle = [row[0] for row in conn.execute(
                    "SELECT s.id FROM simplecache s JOIN simplecache_usage u ON u.id = s.id "
                    "WHERE u.last_used < ? AND s.expires >= ? AND s.id IS NOT NULL",
                    (now - UNUSED_DAYS * DAY, now)) if not row[0].startswith(KEEP_PREFIXES)]
                conn.executemany("DELETE FROM simplecache WHERE id = ?", [(key,) for key in expired + idle])
                conn.execute("DELETE FROM simplecache_usage WHERE id NOT IN "
                             "(SELECT id FROM simplecache WHERE id IS NOT NULL)")
            last = now - interval + 3600 if jumped else now
            conn.execute("PRAGMA user_version = %d" % (last // 60))
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        return last, expired, idle

    def preload(self, stop):
        '''put the most used items in the memory cache, once per Kodi session'''
        started = time.monotonic()
        try:
            now = int(time.time())
            with self.locks[False]:
                conn = self.connection(False)
                rows = conn.execute(
                    "SELECT s.id, s.expires, s.data, s.checksum FROM simplecache s "
                    "JOIN simplecache_usage u ON u.id = s.id WHERE u.hits >= 1 AND s.expires > ? "
                    "AND length(s.data) <= 65536 "
                    # often and recently used: the read count divided by (age in weeks + 1)
                    "ORDER BY u.hits / (1.0 + MAX(? - u.last_used, 0) / 604800.0) DESC, u.last_used DESC LIMIT 100",
                    (now, now)).fetchall() if conn is not None else []
            window = xbmcgui.Window(10000)
            total = loaded = 0
            for key, expires, data, checksum in rows:
                total += len(data)
                if stop() or total > 1048576:
                    break
                if not window.getProperty(key):
                    window.setProperty(key, "[%d, %s, %d]" % (expires, data, checksum or 0))
                    loaded += 1
            del window
            with self.locks[True]:
                conn = self.connection(True)
                if conn is not None:
                    conn.execute("UPDATE simplecache_usage SET hits = (hits + 1) / 2 WHERE hits > 0")
            _log("Preloaded %s items in %d ms" % (loaded, (time.monotonic() - started) * 1000), xbmc.LOGDEBUG)
        except Exception as error:
            _log("preload skipped: %s" % error)
        with self.cv:
            idle = self.users <= 0
        if idle:
            self.close_connections()

    def flush(self, timeout=2):
        current = threading.current_thread()
        if current is self.thread or current is self.owner:
            return
        with self.cv:
            if not self.pending:
                return
            if self.thread is not None:
                self.cv.wait_for(lambda: not self.pending, timeout)
                return
        self.drain(timeout=timeout)

    def release(self):
        with self.cv:
            self.users -= 1
            last = self.users <= 0
        if last:
            with self.cv:
                self.cv.notify_all()  # lets an idle save thread end now
        if not last or threading.current_thread() is self.thread or threading.current_thread() is self.owner:
            return
        if self.reads_to_write():
            self.drain(hits_too=True, timeout=1)
        self.close_connections()

    def shutdown(self):
        # waiting saves, and reads not yet recorded today
        self.drain(hits_too=self.reads_to_write(), timeout=1)
        self.close_connections()


class SimpleCache(object):
    '''simple stateless caching system for Kodi'''
    enable_mem_cache = True
    data_is_json = False
    global_checksum = None
    _exit = False
    _auto_clean_interval = datetime.timedelta(hours=4)
    _win = None
    _busy_tasks = []
    _database = None

    def __init__(self):
        '''Initialize our caching class'''
        self._win = xbmcgui.Window(10000)
        self._monitor = xbmc.Monitor()
        with _STORE.cv:
            _STORE.users += 1
        self.check_cleanup()
        self._start_preload()
        self._log_msg("Initialized")

    def _start_preload(self):
        try:
            _STORE.setup()
            if not _STORE.options["preload"] or self._win.getProperty("simplecache.preload.done"):
                return
            self._win.setProperty("simplecache.preload.done", "done")
            monitor = self._monitor
            threading.Thread(target=_STORE.preload, args=(monitor.abortRequested,),
                             name="simplecache-preload").start()
        except Exception as error:
            self._log_msg("preload not started: %s" % error)

    def close(self):
        '''tell any tasks to stop immediately (as we can be called multithreaded) and cleanup objects'''
        if self._exit:
            return
        self._exit = True
        # wait for all tasks to complete
        while self._busy_tasks and not self._monitor.abortRequested():
            xbmc.sleep(25)
        # _win and _monitor are kept: other threads may still be inside a call
        _STORE.flush()
        _STORE.release()
        self._log_msg("Closed")

    def __del__(self):
        '''make sure close is called'''
        try:
            if not self._exit:
                self.close()
        except Exception:
            pass

    def get(self, endpoint, checksum="", json_data=False):
        '''
            get object from cache and return the results
            endpoint: the (unique) name of the cache object as reference
            checkum: optional argument to check if the checksum in the cacheobject matches the checkum provided
        '''
        checksum = self._get_checksum(checksum)
        cur_time = self._get_timestamp(datetime.datetime.now())
        result = None
        # 1: try memory cache first
        if self.enable_mem_cache:
            result = self._get_mem_cache(endpoint, checksum, cur_time, json_data)

        # 2: fallback to _database cache
        if result is None:
            result = self._get_db_cache(endpoint, checksum, cur_time, json_data)

        if result is not None:
            self._used(endpoint)
        return result

    def set(self, endpoint, data, checksum="", expiration=datetime.timedelta(days=30), json_data=False):
        '''
            set data in cache
        '''
        task_name = "set.%s" % endpoint
        self._busy_tasks.append(task_name)
        try:
            checksum = self._get_checksum(checksum)
            expires = self._get_timestamp(datetime.datetime.now() + expiration)
            if self._exit:
                return
            # serialized once, here: the caller may change the object afterwards
            text = json.dumps(data) if json_data or self.data_is_json else repr(data)
            # memory cache: write to window property
            if self.enable_mem_cache:
                self._set_mem_cache(endpoint, checksum, expires, text)
            # db cache
            _STORE.put(endpoint, (expires, text, checksum))
            # a save records the last use itself
            # a save is noted now; the next day's read is noted again, as in 3.0.0
            self._win.setProperty("simplecache.used.%s" % endpoint, str(int(time.time()) // DAY - RECORD_DAYS + 1))
        finally:
            # remove this task from list
            self._busy_tasks.remove(task_name)

    def check_cleanup(self):
        '''check if cleanup is needed - public method, may be called by calling addon'''
        now = datetime.datetime.now()
        last = self._win.getProperty(CLEAN_PROP)
        try:
            if last and abs(now - eval(last)) < self._auto_clean_interval:
                return
        except Exception:
            pass
        self._win.setProperty(CLEAN_PROP, repr(now))  # claimed; clean() puts in the real time
        try:  # no method of this instance: the caller may close it at once
            threading.Thread(target=_STORE.clean, name="simplecache-clean", args=(
                self._monitor.abortRequested, self._auto_clean_interval.total_seconds())).start()
        except RuntimeError:
            pass

    def _get_mem_cache(self, endpoint, checksum, cur_time, json_data):
        '''
            get cache data from memory cache
            we use window properties because we need to be stateless
        '''
        result = None
        cachedata = self._win.getProperty(endpoint)

        if cachedata:
            if json_data or self.data_is_json:
                cachedata = json.loads(cachedata)
            else:
                cachedata = eval(cachedata)
            if cachedata[0] > cur_time:
                if not checksum or checksum == cachedata[2]:
                    result = cachedata[1]
        return result

    def _set_mem_cache(self, endpoint, checksum, expires, text):
        '''
            window property cache as alternative for memory cache
            usefull for (stateless) plugins
        '''
        self._win.setProperty(endpoint, "[%d, %s, %d]" % (expires, text, checksum))

    def _decode(self, text, json_data):
        return json.loads(text) if json_data or self.data_is_json else eval(text)

    def _used(self, endpoint):
        today = int(time.time()) // DAY
        name = "simplecache.used.%s" % endpoint
        try:
            first = not 0 <= today - int(self._win.getProperty(name)) < RECORD_DAYS
        except ValueError:
            first = True
        if _STORE.used(endpoint, first) and first:
            self._win.setProperty(name, str(today))

    def _get_db_cache(self, endpoint, checksum, cur_time, json_data):
        '''get cache data from a waiting save or from the sqllite _database'''
        if self._exit:
            return None
        row = _STORE.pending.get(endpoint)
        if row is None:
            query = "SELECT expires, data, checksum FROM simplecache WHERE id = ?"
            cache_data = self._run(query, (endpoint,), False)
            row = cache_data.fetchone() if cache_data else None
        if not row or row[0] <= cur_time or (checksum and row[2] != checksum):
            return None
        result = self._decode(row[1], json_data)
        # also set result in memory cache for further access
        if self.enable_mem_cache:
            self._set_mem_cache(endpoint, checksum, row[0], row[1])
        return result

    def _do_cleanup(self):
        '''perform cleanup now'''
        if self._exit or self._monitor.abortRequested():
            return
        self._busy_tasks.append(__name__)
        try:
            self._log_msg("Running cleanup...")
            _STORE.clean(lambda: self._exit or self._monitor.abortRequested(),
                         self._auto_clean_interval.total_seconds(), True)
        finally:
            self._busy_tasks.remove(__name__)

    @staticmethod
    def _expired(value, now):
        try:
            return int(value[1:].split(",", 1)[0]) < now
        except ValueError:
            return True

    def _get_database(self):
        '''the shared read connection (None if the database cannot be used right now)'''
        return _STORE.connection(False)

    def _run(self, query, data, write):
        '''execute on a shared connection, retrying while the database is locked'''
        error = None
        with _STORE.locks[write]:
            for _ in range(10):
                if self._exit or self._monitor.abortRequested():
                    return None
                try:
                    connection = _STORE.connection(True) if write else self._get_database()
                    if connection is None:
                        return None
                    if isinstance(data, list):
                        result = connection.executemany(query, data)
                    elif data:
                        result = connection.execute(query, data)
                    else:
                        result = connection.execute(query)
                    # read everything now: an open cursor would hold the database
                    if getattr(result, "description", None):
                        return _Rows(result.fetchall())
                    return result
                except sqlite3.OperationalError as exc:
                    error = exc
                    if "database is locked" in str(exc):
                        self._log_msg("retrying DB commit...")
                        self._monitor.waitForAbort(0.5)
                    else:
                        break
                except Exception as exc:
                    error = exc
                    if _is_corrupt(exc):
                        _STORE._close_one(write)
                    break
            self._log_msg("_database ERROR ! -- %s" % str(error), xbmc.LOGWARNING)
        return None

    def _execute_sql(self, query, data=None):
        '''run a statement after any waiting saves'''
        if self._exit:
            return None
        _STORE.flush()
        return self._run(query, data, False)

    @staticmethod
    def _log_msg(msg, loglevel=xbmc.LOGDEBUG):
        '''helper to send a message to the kodi log'''
        xbmc.log("Skin Helper Simplecache --> %s" % msg, level=loglevel)

    @staticmethod
    def _get_timestamp(date_time):
        '''Converts a datetime object to unix timestamp'''
        return int(time.mktime(date_time.timetuple()))

    def _get_checksum(self, stringinput):
        '''get int checksum from string'''
        if not stringinput and not self.global_checksum:
            return 0
        if self.global_checksum:
            stringinput = "%s-%s" %(self.global_checksum, stringinput)
        else:
            stringinput = str(stringinput)
        return reduce(lambda x, y: x + y, map(ord, stringinput))


_STORE = _Store()
atexit.register(_STORE.shutdown)


def use_cache(cache_days=14):
    '''
        wrapper around our simple cache to use as decorator
        Usage: define an instance of SimpleCache with name "cache" (self.cache) in your class
        Any method that needs caching just add @use_cache as decorator
        NOTE: use unnamed arguments for calling the method and named arguments for optional settings
    '''
    def decorator(func):
        '''our decorator'''
        def decorated(*args, **kwargs):
            '''process the original method and apply caching of the results'''
            method_class = args[0]
            method_class_name = method_class.__class__.__name__
            cache_str = "%s.%s" % (method_class_name, func.__name__)
            # cache identifier is based on positional args only
            # named args are considered optional and ignored
            for item in args[1:]:
                cache_str += u".%s" % item
            cache_str = cache_str.lower()
            cachedata = method_class.cache.get(cache_str)
            global_cache_ignore = False
            try:
                global_cache_ignore = method_class.ignore_cache
            except Exception:
                pass
            if cachedata is not None and not kwargs.get("ignore_cache", False) and not global_cache_ignore:
                return cachedata
            else:
                result = func(*args, **kwargs)
                method_class.cache.set(cache_str, result, expiration=datetime.timedelta(days=cache_days))
                return result
        return decorated
    return decorator
