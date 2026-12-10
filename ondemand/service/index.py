"""SQLite index of every song from every source: what the catalog and the APIs are served from.

One connection guarded by a lock; WAL mode. Songs are keyed by a stable id (sha1 of "source:rel")."""
import json
import logging
import os
import sqlite3
import threading
import time

log = logging.getLogger("service.index")

SONG_COLS = ("id", "source", "rel", "dir", "title", "singer", "album", "track", "year", "duration", "size", "mtime",
             "lyric", "instr", "is_instr", "hidden", "tags", "language", "pinyin", "pinyin_full", "added", "ref")
SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS songs(
  id TEXT PRIMARY KEY, source TEXT NOT NULL, rel TEXT NOT NULL, dir TEXT NOT NULL,
  title TEXT, singer TEXT, album TEXT, track INTEGER, year INTEGER, duration REAL,
  size INTEGER, mtime REAL, lyric TEXT, instr TEXT, is_instr INTEGER DEFAULT 0, hidden INTEGER DEFAULT 0,
  tags INTEGER DEFAULT 0, language TEXT, pinyin TEXT, pinyin_full TEXT, added REAL, ref TEXT);
CREATE INDEX IF NOT EXISTS songs_dir ON songs(source, dir);
CREATE INDEX IF NOT EXISTS songs_tags ON songs(source, tags);
CREATE TABLE IF NOT EXISTS dirs(source TEXT, path TEXT, mtime REAL, PRIMARY KEY(source, path));
CREATE TABLE IF NOT EXISTS source_state(source TEXT PRIMARY KEY, data TEXT);
"""


class Index:
    def __init__(self, path=":memory:"):
        self.path = str(path)
        if self.path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
        self.lock = threading.RLock()
        self.db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript(SCHEMA)
        if "ref" not in [r["name"] for r in self.db.execute("PRAGMA table_info(songs)")]:      # index made by v0.2
            self.db.execute("ALTER TABLE songs ADD COLUMN ref TEXT")
        row = self.db.execute("SELECT v FROM meta WHERE k='version'").fetchone()
        self.version = int(row["v"]) if row else 0
        log.info("index %s: %d songs, version %d", self.path, self.count(), self.version)

    def close(self):
        with self.lock:
            self.db.close()

    def bump(self):
        with self.lock:
            self.version += 1
            self.db.execute("INSERT OR REPLACE INTO meta(k,v) VALUES('version',?)", (str(self.version),))

    def get_meta(self, key, default=None):
        with self.lock:
            row = self.db.execute("SELECT v FROM meta WHERE k=?", (key,)).fetchone()
        return row["v"] if row else default

    def set_meta(self, key, value):
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO meta(k,v) VALUES(?,?)", (key, value))

    # -- songs
    def get(self, sid):
        with self.lock:
            return self.db.execute("SELECT * FROM songs WHERE id=?", (sid,)).fetchone()

    def listing(self, hidden=False):
        with self.lock:
            sql = "SELECT * FROM songs" + ("" if hidden else " WHERE hidden=0") + " ORDER BY singer, album, track, title"
            return self.db.execute(sql).fetchall()

    def count(self, source=None, hidden=None):
        q, args = "SELECT COUNT(*) FROM songs WHERE 1=1", []
        if source:
            q, args = q + " AND source=?", args + [source]
        if hidden is not None:
            q, args = q + " AND hidden=?", args + [1 if hidden else 0]
        with self.lock:
            return self.db.execute(q, args).fetchone()[0]

    def songs_in_dir(self, source, d):
        with self.lock:
            return self.db.execute("SELECT * FROM songs WHERE source=? AND dir=?", (source, d)).fetchall()

    def songs_of(self, source, where="1=1", args=(), limit=0):
        with self.lock:
            return self.db.execute("SELECT * FROM songs WHERE source=? AND %s%s" % (where, " LIMIT %d" % limit if limit else ""),
                                   (source,) + tuple(args)).fetchall()

    def upsert_many(self, rows):
        if not rows:
            return
        cols = ",".join(SONG_COLS)
        marks = ",".join("?" * len(SONG_COLS))
        update = ",".join("%s=excluded.%s" % (c, c) for c in SONG_COLS if c not in ("id", "added"))
        with self.lock:
            self.db.execute("BEGIN")
            try:
                self.db.executemany("INSERT INTO songs(%s) VALUES(%s) ON CONFLICT(id) DO UPDATE SET %s" % (cols, marks, update),
                                    [tuple(r.get(c) for c in SONG_COLS) for r in rows])
                self.db.execute("COMMIT")
            except Exception:
                self.db.execute("ROLLBACK")
                raise
        log.debug("upsert %d songs", len(rows))

    def update(self, sid, **fields):
        if not fields:
            return
        with self.lock:
            self.db.execute("UPDATE songs SET %s WHERE id=?" % ",".join("%s=?" % k for k in fields), tuple(fields.values()) + (sid,))

    def update_many(self, updates):
        """updates: list of (id, {col: value})."""
        with self.lock:
            self.db.execute("BEGIN")
            try:
                for sid, fields in updates:
                    self.db.execute("UPDATE songs SET %s WHERE id=?" % ",".join("%s=?" % k for k in fields), tuple(fields.values()) + (sid,))
                self.db.execute("COMMIT")
            except Exception:
                self.db.execute("ROLLBACK")
                raise

    def delete(self, ids):
        ids = list(ids)
        with self.lock:
            for i in range(0, len(ids), 500):
                chunk = ids[i:i + 500]
                self.db.execute("DELETE FROM songs WHERE id IN (%s)" % ",".join("?" * len(chunk)), chunk)
        if ids:
            log.debug("deleted %d songs", len(ids))

    def search(self, q, limit=50):
        like = "%" + q.lower().replace("%", "") + "%"
        with self.lock:
            return self.db.execute(
                "SELECT * FROM songs WHERE hidden=0 AND (lower(title) LIKE ? OR lower(singer) LIKE ? OR lower(album) LIKE ? "
                "OR lower(pinyin) LIKE ? OR lower(pinyin_full) LIKE ?) ORDER BY singer, album, track, title LIMIT ?",
                (like, like, like, like, like, limit)).fetchall()

    # -- directories (the cheap scan compares their modification times)
    def dir_mtimes(self, source):
        with self.lock:
            return {r["path"]: r["mtime"] for r in self.db.execute("SELECT path, mtime FROM dirs WHERE source=?", (source,))}

    def set_dirs(self, source, mtimes):
        with self.lock:
            self.db.executemany("INSERT OR REPLACE INTO dirs(source,path,mtime) VALUES(?,?,?)", [(source, p, m) for p, m in mtimes.items()])

    def drop_dirs(self, source, paths):
        with self.lock:
            self.db.executemany("DELETE FROM dirs WHERE source=? AND path=?", [(source, p) for p in paths])

    # -- per-source state
    def save_state(self, source, data):
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO source_state(source,data) VALUES(?,?)", (source, json.dumps(data)))

    def load_state(self, source):
        with self.lock:
            row = self.db.execute("SELECT data FROM source_state WHERE source=?", (source,)).fetchone()
        return json.loads(row["data"]) if row else {}
