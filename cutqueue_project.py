"""Persist the local editor's demo sources, cache, and rendered revisions."""

from contextlib import closing
from errno import EEXIST, ENOTEMPTY
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Lock

from cutqueue import DEMO_COLORS, generate_demo, render, temporary_path


class Project:
    def __init__(self, directory: Path):
        self.directory = directory.resolve()
        self.directory.mkdir(parents=True, exist_ok=True)
        self.sources = self.directory / "sources"
        self.cache = self.directory / "cache"
        self.database = self.directory / "revisions.sqlite3"
        self.render_lock = Lock()
        self.prepare_sources()
        self.initial_clips = json.loads((self.sources / "abc.json").read_text(encoding="utf-8"))["clips"]
        with closing(sqlite3.connect(self.database)) as database, database:
            database.execute("""
                CREATE TABLE IF NOT EXISTS revisions (
                    id INTEGER PRIMARY KEY,
                    edit_json TEXT NOT NULL,
                    reused INTEGER NOT NULL,
                    encoded INTEGER NOT NULL,
                    preview BLOB NOT NULL
                )
            """)

    def prepare_sources(self):
        if not self.sources.exists():
            with TemporaryDirectory(prefix=".sources-", dir=self.directory) as staging:
                generated = Path(staging) / "sources"
                generate_demo(generated)
                try:
                    generated.rename(self.sources)
                except OSError as error:
                    # Another instance may have finished generating the demo first.
                    if error.errno not in (EEXIST, ENOTEMPTY):
                        raise
        required = ["abc.json", *(f"{label}.mp4" for label in DEMO_COLORS)]
        if not all((self.sources / name).is_file() for name in required):
            raise ValueError(f"Project demo sources are incomplete in {self.sources}.")

    def render_preview(self, clips):
        with (
            self.render_lock,
            temporary_path(self.sources, ".json") as edit,
            temporary_path(self.directory, ".mp4") as output,
        ):
            timeline = json.dumps({"clips": clips})
            edit.write_text(timeline, encoding="utf-8")
            counts = render(edit, output, self.cache)
            preview = output.read_bytes()
            with closing(sqlite3.connect(self.database)) as database, database:
                revision_id = database.execute(
                    "INSERT INTO revisions (edit_json, reused, encoded, preview) VALUES (?, ?, ?, ?)",
                    (timeline, counts["reused"], counts["encoded"], preview),
                ).lastrowid
            return preview, counts, revision_id

    def revisions(self):
        with closing(sqlite3.connect(self.database)) as database:
            rows = database.execute("SELECT id, edit_json, reused, encoded FROM revisions ORDER BY id DESC")
            return [
                {"id": revision_id, "clips": json.loads(edit_json)["clips"], "reused": reused, "encoded": encoded}
                for revision_id, edit_json, reused, encoded in rows
            ]

    def saved_preview(self, revision_id: str) -> bytes | None:
        with closing(sqlite3.connect(self.database)) as database:
            row = database.execute("SELECT preview FROM revisions WHERE id = ?", (revision_id,)).fetchone()
            return row[0] if row else None
