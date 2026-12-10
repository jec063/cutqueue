"""Process the local project's durable render queue in submission order."""

import logging
import sqlite3
from threading import Condition, Thread

from cutqueue import DEFAULT_PROFILE_NAME
from cutqueue_project import Project, RenderCancelled


LOG = logging.getLogger(__name__)
ACTIVE = {"queued", "running", "cancelling"}


class RenderWorker:
    def __init__(self, project: Project):
        self.project = project
        self.changed = Condition()
        self.stopping = False
        # Hold the SQLite writer lock on a separate file so HTTP readers and
        # submitters can keep using the project database during a render.
        self.owner = sqlite3.connect(project.directory / "worker-lock.sqlite3", timeout=0)
        try:
            self.owner.execute("BEGIN IMMEDIATE")
        except sqlite3.Error as error:
            self.owner.close()
            if error.sqlite_errorcode in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise RuntimeError("This project already has a running render worker.") from error
            raise
        try:
            self.project.maintain_cache([])
            self.project.recover_jobs()
            self.thread = Thread(target=self.run, name="cutqueue-render-worker")
            self.thread.start()
        except BaseException:
            self.owner.close()
            raise

    def submit(self, clips, *, profile: str = DEFAULT_PROFILE_NAME) -> int:
        with self.changed:
            if self.stopping:
                raise RuntimeError("The render worker is stopping.")
            job_id = self.project.enqueue(clips, profile=profile)
            self.changed.notify_all()
            return job_id

    def cancel(self, job_id):
        with self.changed:
            job = self.project.cancel_job(job_id)
            if job is None:
                raise LookupError("Render job not found.")
            if job["status"] not in {"cancelling", "cancelled"}:
                raise ValueError("This render job has already finished.")
            self.changed.notify_all()
            return job

    def retry(self, job_id):
        with self.changed:
            if self.stopping:
                raise RuntimeError("The render worker is stopping.")
            job = self.project.job(job_id)
            if job is None:
                raise LookupError("Render job not found.")
            if job["status"] not in {"failed", "cancelled"}:
                raise ValueError("Only failed or canceled jobs can be retried.")
            retry = self.project.retry_job(job_id)
            self.changed.notify_all()
            return retry

    def wait(self, job_id):
        with self.changed:
            while not self.stopping:
                job = self.project.job(job_id)
                if job["status"] not in ACTIVE:
                    return job
                self.changed.wait()
            raise RuntimeError("The render worker is stopping. The job will resume on restart.")

    def next_job(self):
        with self.changed:
            while not self.stopping:
                try:
                    job = self.project.claim_job()
                except sqlite3.Error:
                    LOG.exception("Could not claim a render job")
                    self.changed.wait(timeout=1)
                    continue
                if job:
                    return job
                self.changed.wait()
            return None

    def run(self):
        while job := self.next_job():
            job_id, timeline = job
            try:
                self.project.render_job(job_id, timeline)
            except Exception as error:
                if not isinstance(error, RenderCancelled):
                    LOG.exception("Render job %s failed", job_id)
                self.finish_unsuccessful_job(job_id)
            finally:
                with self.changed:
                    self.changed.notify_all()

    def finish_unsuccessful_job(self, job_id):
        with self.changed:
            while not self.stopping:
                try:
                    self.project.finish_unsuccessful_job(job_id)
                    return
                except sqlite3.Error:
                    LOG.exception("Could not finish render job %s", job_id)
                    self.changed.wait(timeout=1)

    def close(self):
        with self.changed:
            self.stopping = True
            self.changed.notify_all()
        self.thread.join()
        self.owner.close()
