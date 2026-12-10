"""The catalog: songs from the index, resolved to files through their source, plus the instrumental cache."""
import re
from pathlib import Path

from sources import VIDEO_EXT


class Song:
    """A row of the index with access to its files through the source it came from."""

    def __init__(self, row, source):
        self.row, self.src = row, source

    def __getattr__(self, key):
        try:
            return self.row[key]
        except (IndexError, KeyError):
            raise AttributeError(key) from None

    @property
    def path(self):
        return self.src.path_of(self.row)

    def fetch(self):
        """Local file with the audio (downloaded first for a remote source)."""
        return self.src.fetch(self.row)

    @property
    def lyric(self):
        return self.src.lyric_path(self.row)

    @property
    def instrumental_src(self):
        """File of a standalone instrumental that already exists for this song, if any."""
        return self.src.instr_path(self.row)

    @property
    def video(self):
        return Path(self.row["rel"]).suffix.lower() in VIDEO_EXT


class Catalog:
    def __init__(self, index, sources, cache_dir, fmt="mp3"):
        self.index, self.sources = index, sources
        self.cache, self.fmt = Path(cache_dir).resolve(), fmt

    def _wrap(self, row):
        src = self.sources.get(row["source"])
        return Song(row, src) if src else None

    def get(self, sid):
        row = self.index.get(sid)
        return self._wrap(row) if row else None

    def all(self):
        return [s for s in (self._wrap(r) for r in self.index.listing()) if s]

    def search(self, q, limit=50):
        return [s for s in (self._wrap(r) for r in self.index.search(q, limit)) if s]

    def cache_path(self, song):
        """<cache dir>/<source>/<library path without extension>.accompany.<format>"""
        root = self.cache / song.source
        p = root / (str(Path(song.rel).with_suffix("")) + ".accompany." + self.fmt)
        try:
            p.resolve().relative_to(root.resolve())
        except ValueError:                      # a '..' or absolute path from remote metadata must not leave the cache
            p = root / "_unsafe" / (re.sub(r"[^A-Za-z0-9_.-]", "_", str(song.id)) + ".accompany." + self.fmt)
        return p

    def ready_path(self, song):
        """The instrumental file when it exists: a paired standalone file or the cached split."""
        p = song.instrumental_src
        if p:
            return p
        p = self.cache_path(song)
        return p if p.is_file() and p.stat().st_size > 0 else None

    def cached_count(self):
        return sum(1 for _ in self.cache.rglob("*.accompany." + self.fmt)) if self.cache.is_dir() else 0
