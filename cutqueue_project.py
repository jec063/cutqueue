"""Persist the local editor's demo sources, cache, and rendered revisions."""

from contextlib import closing
from errno import EEXIST, ENOTEMPTY
import json
import logging
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

from cutqueue import (
    DEFAULT_PROFILE_NAME, DEMO_COLORS, generate_demo, parse_edit_list, plan_render,
    render_with_diagnostics, temporary_path,
)
from cutqueue_cache import SegmentCache
from cutqueue_compare import compare_edits
from cutqueue_media import MOV_INPUT, MediaLibrary


LOG = logging.getLogger(__name__)
JOB_STATUS_QUERY = """
    SELECT jobs.id, jobs.status, jobs.revision_id, revisions.reused, revisions.encoded, jobs.error, jobs.retry_of
    FROM jobs LEFT JOIN revisions ON revisions.id = jobs.revision_id
"""


class RenderCancelled(Exception):
    """The job stopped before publishing a revision."""


def initialize_jobs(database):
    columns = {column[1] for column in database.execute("PRAGMA table_info(jobs)")}
    upgrade = bool(columns) and "retry_of" not in columns
    if upgrade:
        database.execute("ALTER TABLE jobs RENAME TO jobs_before_controls")
    database.execute("""
        CREATE TABLE IF NOT EXISTS jobs (
            id INTEGER PRIMARY KEY,
            edit_json TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('queued', 'running', 'succeeded', 'failed', 'cancelling', 'cancelled')),
            revision_id INTEGER REFERENCES revisions(id),
            error TEXT,
            retry_of INTEGER UNIQUE REFERENCES jobs(id)
        )
    """)
    if upgrade:
        database.execute("""
            INSERT INTO jobs (id, edit_json, status, revision_id, error)
            SELECT id, edit_json, status, revision_id, error FROM jobs_before_controls
        """)
        database.execute("DROP TABLE jobs_before_controls")
    database.execute("CREATE INDEX IF NOT EXISTS jobs_by_status ON jobs(status, id)")


class Project:
    def __init__(self, directory: Path, *, cache_budget_bytes: int | None = None):
        self.directory = directory.resolve()
        self.directory.mkdir(parents=True, exist_ok=True)
        self.sources = self.directory / "sources"
        self.cache = self.directory / "cache"
        self.database = self.directory / "revisions.sqlite3"
        self.prepare_sources()
        self.initial_clips = json.loads((self.sources / "abc.json").read_text(encoding="utf-8"))["clips"]
        with closing(sqlite3.connect(self.database)) as database, database:
            database.execute("BEGIN IMMEDIATE")
            database.execute("""
                CREATE TABLE IF NOT EXISTS revisions (
                    id INTEGER PRIMARY KEY,
                    edit_json TEXT NOT NULL,
                    reused INTEGER NOT NULL,
                    encoded INTEGER NOT NULL,
                    preview BLOB NOT NULL
                )
            """)
            initialize_jobs(database)
            database.execute("""
                CREATE TABLE IF NOT EXISTS render_diagnostics (
                    revision_id INTEGER PRIMARY KEY REFERENCES revisions(id),
                    diagnostics_json TEXT NOT NULL
                )
            """)
        self.media = MediaLibrary(self.sources, self.database)
        self.segment_cache = SegmentCache(self.cache, self.database, cache_budget_bytes)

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

    def enqueue(self, clips, *, profile: str = DEFAULT_PROFILE_NAME) -> int:
        edit = {"clips": clips}
        if profile != DEFAULT_PROFILE_NAME:
            edit["profile"] = profile
        with closing(sqlite3.connect(self.database)) as database, database:
            job = database.execute(
                "INSERT INTO jobs (edit_json, status) VALUES (?, 'queued')",
                (json.dumps(edit),),
            )
            return job.lastrowid

    def recover_jobs(self):
        with closing(sqlite3.connect(self.database)) as database, database:
            database.execute("""
                UPDATE jobs SET status = CASE status WHEN 'running' THEN 'queued' ELSE 'cancelled' END
                WHERE status IN ('running', 'cancelling')
            """)

    def cancel_job(self, job_id):
        with closing(sqlite3.connect(self.database)) as database, database:
            database.execute("""
                UPDATE jobs SET status = CASE status WHEN 'queued' THEN 'cancelled' ELSE 'cancelling' END
                WHERE id = ? AND status IN ('queued', 'running')
            """, (job_id,))
        return self.job(job_id)

    def retry_job(self, job_id):
        with closing(sqlite3.connect(self.database)) as database, database:
            database.execute("""
                INSERT INTO jobs (edit_json, status, retry_of)
                SELECT edit_json, 'queued', id FROM jobs WHERE id = ?
                ON CONFLICT(retry_of) DO NOTHING
            """, (job_id,))
            retry_id = database.execute("SELECT id FROM jobs WHERE retry_of = ?", (job_id,)).fetchone()[0]
        return self.job(retry_id)

    def claim_job(self):
        # Only the worker holding the project lock can claim jobs.
        with closing(sqlite3.connect(self.database)) as database, database:
            job = database.execute(
                "SELECT id, edit_json FROM jobs WHERE status = 'queued' ORDER BY id LIMIT 1",
            ).fetchone()
            if job:
                database.execute("UPDATE jobs SET status = 'running' WHERE id = ?", (job[0],))
            return job

    def source_options(self):
        return {(self.sources / source).resolve(): MOV_INPUT for source in self.media.sources()}

    def cache_plan(self, clips, *, profile: str = DEFAULT_PROFILE_NAME):
        timeline = parse_edit_list(json.dumps({"clips": clips, "profile": profile}), self.sources)
        return plan_render(timeline, self.cache, source_options=self.source_options())

    def maintain_cache(self, used: list[Path]):
        try:
            self.segment_cache.maintain(used)
        except (OSError, sqlite3.Error):
            LOG.exception("Could not maintain the segment cache")

    def render_job(self, job_id, timeline):
        def check_cancelled():
            with closing(sqlite3.connect(self.database)) as database:
                if database.execute("SELECT status FROM jobs WHERE id = ?", (job_id,)).fetchone()[0] == "cancelling":
                    raise RenderCancelled()

        used = []
        try:
            with (
                temporary_path(self.sources, ".json") as edit,
                temporary_path(self.directory, ".mp4") as output,
            ):
                edit.write_text(timeline, encoding="utf-8")
                counts, diagnostics = render_with_diagnostics(
                    edit, output, self.cache, source_options=self.source_options(), check_cancelled=check_cancelled,
                    record_segment_use=used.append,
                )
                preview = output.read_bytes()
        finally:
            self.maintain_cache(used)
        with closing(sqlite3.connect(self.database)) as database, database:
            # Serialize a cancellation request with publication of the revision.
            database.execute("BEGIN IMMEDIATE")
            if database.execute("SELECT status FROM jobs WHERE id = ?", (job_id,)).fetchone()[0] == "cancelling":
                raise RenderCancelled()
            revision_id = database.execute(
                "INSERT INTO revisions (edit_json, reused, encoded, preview) VALUES (?, ?, ?, ?)",
                (timeline, counts["reused"], counts["encoded"], preview),
            ).lastrowid
            database.execute(
                "INSERT INTO render_diagnostics (revision_id, diagnostics_json) VALUES (?, ?)",
                (revision_id, json.dumps(diagnostics)),
            )
            database.execute(
                "UPDATE jobs SET status = 'succeeded', revision_id = ? WHERE id = ?",
                (revision_id, job_id),
            )

    def finish_unsuccessful_job(self, job_id):
        with closing(sqlite3.connect(self.database)) as database, database:
            database.execute("""
                UPDATE jobs
                SET status = CASE status WHEN 'cancelling' THEN 'cancelled' ELSE 'failed' END,
                    error = CASE status WHEN 'cancelling' THEN NULL ELSE 'Render failed. Check the server log.' END
                WHERE id = ? AND status IN ('running', 'cancelling')
            """, (job_id,))

    def job(self, job_id):
        with closing(sqlite3.connect(self.database)) as database:
            database.row_factory = sqlite3.Row
            row = database.execute(JOB_STATUS_QUERY + " WHERE jobs.id = ?", (job_id,)).fetchone()
            return dict(row) if row else None

    def jobs(self):
        with closing(sqlite3.connect(self.database)) as database:
            database.row_factory = sqlite3.Row
            return [dict(row) for row in database.execute(JOB_STATUS_QUERY + " ORDER BY jobs.id DESC")]

    def revisions(self):
        with closing(sqlite3.connect(self.database)) as database:
            rows = database.execute("""
                SELECT id, edit_json, reused, encoded, diagnostics_json
                FROM revisions LEFT JOIN render_diagnostics ON revisions.id = render_diagnostics.revision_id
                ORDER BY id DESC
            """)
            revisions = []
            for revision_id, edit_json, reused, encoded, diagnostics_json in rows:
                edit = json.loads(edit_json)
                revision = {"id": revision_id, "clips": edit["clips"], "reused": reused, "encoded": encoded}
                if "profile" in edit:
                    revision["profile"] = edit["profile"]
                if diagnostics_json is not None:
                    revision["diagnostics"] = json.loads(diagnostics_json)
                revisions.append(revision)
            return revisions

    def saved_preview(self, revision_id: str | int) -> bytes | None:
        with closing(sqlite3.connect(self.database)) as database:
            row = database.execute("SELECT preview FROM revisions WHERE id = ?", (revision_id,)).fetchone()
            return row[0] if row else None

    def revision_diff(self, before_id: str, after_id: str):
        with closing(sqlite3.connect(self.database)) as database:
            rows = database.execute("SELECT id, edit_json FROM revisions WHERE id IN (?, ?)", (before_id, after_id))
            edits = {str(revision_id): json.loads(edit_json) for revision_id, edit_json in rows}
        if before_id not in edits or after_id not in edits:
            return None
        return compare_edits(edits[before_id], edits[after_id])
