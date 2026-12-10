"""Track and bound the editor's regenerable segment cache."""

from contextlib import closing
from pathlib import Path
import re
import sqlite3
from stat import S_ISREG


SEGMENT_FILE = re.compile(r"[0-9a-f]{64}\.mp4")


class SegmentCache:
    def __init__(self, directory: Path, database_path: Path, budget_bytes: int | None = None):
        if budget_bytes is not None and budget_bytes < 0:
            raise ValueError("The cache budget must be nonnegative.")
        self.directory = directory
        self.database_path = database_path
        self.budget_bytes = budget_bytes
        with closing(sqlite3.connect(database_path)) as database, database:
            database.execute("""
                CREATE TABLE IF NOT EXISTS cache_use (
                    segment TEXT PRIMARY KEY,
                    last_used INTEGER NOT NULL
                )
            """)

    def entries(self):
        try:
            paths = list(self.directory.iterdir())
        except FileNotFoundError:
            return
        for path in paths:
            if not SEGMENT_FILE.fullmatch(path.name):
                continue
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            if S_ISREG(info.st_mode):
                yield path, info

    def stats(self):
        sizes = [info.st_size for _, info in self.entries()]
        return {"segments": len(sizes), "bytes": sum(sizes), "budget_bytes": self.budget_bytes}

    def maintain(self, used: list[Path]):
        """Record hits and encodes, then evict with the render worker idle."""
        if not used and self.budget_bytes is None:
            return
        with closing(sqlite3.connect(self.database_path)) as database, database:
            if used:
                latest = database.execute("SELECT COALESCE(MAX(last_used), 0) FROM cache_use").fetchone()[0]
                database.executemany("""
                    INSERT INTO cache_use VALUES (?, ?)
                    ON CONFLICT(segment) DO UPDATE SET last_used = excluded.last_used
                """, ((path.name, order) for order, path in enumerate(used, start=latest + 1)))
            if self.budget_bytes is not None:
                self.evict(database, self.budget_bytes)

    def evict(self, database, budget: int):
        entries = list(self.entries())
        remaining = sum(info.st_size for _, info in entries)
        if remaining <= budget:
            return
        use_order = dict(database.execute("SELECT segment, last_used FROM cache_use"))

        def priority(entry):
            path, info = entry
            # A segment larger than the whole budget cannot be retained.
            return info.st_size <= budget, use_order.get(path.name, 0), info.st_mtime_ns, path.name

        for path, info in sorted(entries, key=priority):
            if remaining <= budget:
                break
            path.unlink(missing_ok=True)
            database.execute("DELETE FROM cache_use WHERE segment = ?", (path.name,))
            remaining -= info.st_size
