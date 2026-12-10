"""Serve CutQueue's local editor and project media library."""

import argparse
from dataclasses import asdict
from decimal import Decimal, DecimalException
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import sqlite3
from urllib.parse import parse_qs

from cutqueue import DEFAULT_PROFILE_NAME, DEMO_COLORS, DEMO_DURATION, FPS, PREVIEW_PROFILES, time_to_frame, validate_profile
from cutqueue_media import MAX_MEDIA_BYTES
from cutqueue_project import Project
from cutqueue_worker import RenderWorker


ASSETS = Path(__file__).resolve().parent / "web"
ROUTES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/editor.css": ("editor.css", "text/css; charset=utf-8"),
    "/editor.js": ("editor.js", "text/javascript; charset=utf-8"),
}
DEMO_SOURCES = {
    f"{label}.mp4": {"label": label, "color": "#" + color[2:], "duration": DEMO_DURATION}
    for label, color in DEMO_COLORS.items()
}
MAX_CLIPS = 24
MAX_EDIT_BYTES = 16_384
SAVED_PREVIEW = re.compile(r"/api/revisions/([1-9][0-9]*)/preview\.mp4")
JOB = re.compile(r"/api/jobs/([1-9][0-9]*)")
JOB_CONTROL = re.compile(r"/api/jobs/([1-9][0-9]*)/(cancel|retry)")
SOURCE_THUMBNAIL = re.compile(r"/api/sources/(media-[0-9a-f]{64}\.mp4)/thumbnail\.jpg")


def validate_edit(body: bytes, sources: dict) -> tuple[list[dict], str]:
    try:
        document = json.loads(body.decode("utf-8"), parse_float=Decimal, parse_int=Decimal)
    except (ValueError, DecimalException, RecursionError) as error:
        raise ValueError("Send a valid JSON edit list.") from error
    clips = document.get("clips") if isinstance(document, dict) else None
    if not isinstance(clips, list) or not 1 <= len(clips) <= MAX_CLIPS:
        raise ValueError(f"Add between 1 and {MAX_CLIPS} clips to the timeline.")
    profile = validate_profile(document.get("profile", DEFAULT_PROFILE_NAME))

    validated = []
    for index, clip in enumerate(clips, start=1):
        source = clip.get("source") if isinstance(clip, dict) else None
        if not isinstance(source, str) or source not in sources:
            raise ValueError(f"Clip {index} must use a source from the media library.")
        start, end = clip.get("start"), clip.get("end")
        if not all(
            isinstance(time, Decimal) and time.is_finite() and -6 <= time.as_tuple().exponent <= 6
            for time in (start, end)
        ):
            raise ValueError(f"Clip {index} needs numeric trim times with up to six decimal places.")
        duration = Decimal(str(sources[source]["duration"]))
        if not 0 <= start < end <= duration or time_to_frame(start) == time_to_frame(end):
            raise ValueError(f"Clip {index} must span at least one frame between 0 and {duration} seconds.")
        validated.append({"source": source, "start": float(start), "end": float(end)})
    return validated, profile


class EditorHandler(BaseHTTPRequestHandler):
    def reply(self, status, content_type, body, headers=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for name, value in (headers or {}).items():
            self.send_header(name, str(value))
        self.end_headers()
        self.wfile.write(body)

    def reply_json(self, status, data, headers=None):
        self.reply(status, "application/json", json.dumps(data).encode("utf-8"), headers)

    def do_GET(self):
        path, _, query = self.path.partition("?")
        if path == "/api/revision-diff":
            self.reply_revision_diff(query)
            return
        preview_route = SAVED_PREVIEW.fullmatch(self.path)
        job_route = JOB.fullmatch(self.path)
        thumbnail_route = SOURCE_THUMBNAIL.fullmatch(self.path)
        if self.path == "/api/demo":
            try:
                sources = self.server.sources()
            except sqlite3.Error as error:
                self.log_error("Media library unavailable: %s", error)
                self.reply_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "Could not read the media library."})
                return
            self.reply_json(HTTPStatus.OK, {
                "sources": sources, "clips": self.server.project.initial_clips, "maxClips": MAX_CLIPS,
                "profiles": {name: asdict(profile) for name, profile in PREVIEW_PROFILES.items()},
                "defaultProfile": DEFAULT_PROFILE_NAME, "fps": FPS,
            })
        elif self.path in ROUTES:
            asset, content_type = ROUTES[self.path]
            self.reply(HTTPStatus.OK, content_type, (ASSETS / asset).read_bytes())
        elif self.path == "/api/cache":
            self.reply_cache_stats()
        elif self.path == "/api/revisions":
            try:
                revisions = self.server.project.revisions()
            except sqlite3.Error as error:
                self.log_error("History unavailable: %s", error)
                self.reply_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "Could not read revision history."})
                return
            self.reply_json(HTTPStatus.OK, revisions)
        elif preview_route:
            self.reply_saved_preview(preview_route[1])
        elif self.path == "/api/jobs" or job_route:
            self.reply_jobs(job_route[1] if job_route else None)
        elif thumbnail_route:
            self.reply_source_thumbnail(thumbnail_route[1])
        else:
            self.reply_json(HTTPStatus.NOT_FOUND, {"error": "Page not found."})

    def reply_revision_diff(self, query):
        params = parse_qs(query)
        before = params.get("from", [])
        after = params.get("to", [])
        if len(before) != 1 or len(after) != 1 or not all(
            re.fullmatch(r"[1-9][0-9]{0,18}", value) for value in (*before, *after)
        ):
            self.reply_json(HTTPStatus.BAD_REQUEST, {"error": "Choose the two revision IDs to compare."})
            return
        try:
            comparison = self.server.project.revision_diff(before[0], after[0])
        except sqlite3.Error as error:
            self.log_error("Revision comparison unavailable: %s", error)
            self.reply_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "Could not compare these revisions."})
            return
        if comparison is None:
            self.reply_json(HTTPStatus.NOT_FOUND, {"error": "One or both revisions are unavailable."})
        else:
            self.reply_json(HTTPStatus.OK, comparison)

    def reply_cache_stats(self):
        try:
            stats = self.server.project.segment_cache.stats()
        except OSError as error:
            self.log_error("Cache usage unavailable: %s", error)
            self.reply_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "Could not read cache usage."})
            return
        self.reply_json(HTTPStatus.OK, stats)

    def reply_saved_preview(self, revision_id):
        try:
            preview = self.server.project.saved_preview(revision_id)
        except sqlite3.Error as error:
            self.log_error("Saved preview unavailable: %s", error)
            self.reply_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "Could not read the saved preview."})
            return
        if preview is None:
            self.reply_json(HTTPStatus.NOT_FOUND, {"error": "Saved preview not found."})
        else:
            self.reply(HTTPStatus.OK, "video/mp4", preview)

    def reply_jobs(self, job_id):
        project = self.server.project
        try:
            jobs = project.jobs() if job_id is None else project.job(job_id)
        except sqlite3.Error as error:
            self.log_error("Render queue unavailable: %s", error)
            self.reply_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "Could not read the render queue."})
            return
        if jobs is None:
            self.reply_json(HTTPStatus.NOT_FOUND, {"error": "Render job not found."})
        else:
            self.reply_json(HTTPStatus.OK, jobs)

    def reply_source_thumbnail(self, source):
        try:
            thumbnail = self.server.project.media.thumbnail(source)
        except sqlite3.Error as error:
            self.log_error("Source thumbnail unavailable: %s", error)
            self.reply_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "Could not read the source thumbnail."})
            return
        if thumbnail is None:
            self.reply_json(HTTPStatus.NOT_FOUND, {"error": "Source thumbnail not found."})
        else:
            self.reply(HTTPStatus.OK, "image/jpeg", thumbnail)

    def content_length(self) -> int:
        try:
            return int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return 0

    def import_source(self, name):
        if self.headers.get_content_type() != "application/octet-stream":
            self.reply_json(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, {"error": "Send the video file as binary data."})
            return
        length = self.content_length()
        if length > MAX_MEDIA_BYTES:
            self.reply_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "Choose a video up to 256 MiB."})
            return
        if length <= 0:
            self.reply_json(HTTPStatus.BAD_REQUEST, {"error": "Choose a nonempty video file."})
            return
        try:
            source, details, created = self.server.project.media.import_video(name, length, self.rfile)
        except ValueError as error:
            self.reply_json(HTTPStatus.UNPROCESSABLE_ENTITY, {"error": str(error)})
            return
        except (OSError, sqlite3.Error) as error:
            self.log_error("Source import failed: %s", error)
            self.reply_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "Could not save the video. Check the server log."})
            return
        self.reply_json(HTTPStatus.CREATED if created else HTTPStatus.OK, {"source": source, "details": details})

    def do_POST(self):
        path, _, query = self.path.partition("?")
        if path == "/api/sources":
            names = parse_qs(query).get("name", [])
            self.import_source(names[0] if len(names) == 1 else "")
            return
        if job_control := JOB_CONTROL.fullmatch(self.path):
            self.control_job(*job_control.groups())
            return
        if self.path not in ("/api/jobs", "/api/render", "/api/render-plan"):
            self.reply_json(HTTPStatus.NOT_FOUND, {"error": "Page not found."})
            return
        if self.headers.get_content_type() != "application/json":
            self.reply_json(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, {"error": "Send an application/json edit list."})
            return
        length = self.content_length()
        if not 1 <= length <= MAX_EDIT_BYTES:
            self.reply_json(HTTPStatus.BAD_REQUEST, {"error": "Missing or oversized edit list."})
            return

        body = self.rfile.read(length)
        try:
            clips, profile = validate_edit(body, self.server.sources())
        except ValueError as error:
            self.reply_json(HTTPStatus.BAD_REQUEST, {"error": str(error)})
            return
        except sqlite3.Error as error:
            self.log_error("Media library unavailable: %s", error)
            self.reply_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "Could not read the media library."})
            return

        if self.path == "/api/render-plan":
            self.reply_render_plan(clips, profile)
            return

        try:
            worker = self.server.worker
            job_id = worker.submit(clips, profile=profile)
            if self.path == "/api/jobs":
                self.reply_json(HTTPStatus.ACCEPTED, {"id": job_id, "status": "queued"}, {
                    "Location": f"/api/jobs/{job_id}",
                })
                return
            # The original endpoint waits for the same worker and returns the MP4.
            job = worker.wait(job_id)
            if job["status"] == "failed":
                self.reply_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": job["error"]})
                return
            if job["status"] == "cancelled":
                self.reply_json(HTTPStatus.CONFLICT, {"error": "The render job was canceled."})
                return
            preview = self.server.project.saved_preview(job["revision_id"])
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
            self.log_error("Render failed: %s", error)
            self.reply_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "Render failed. Check the server log."})
            return
        self.reply(HTTPStatus.OK, "video/mp4", preview, {
            "X-CutQueue-Reused": job["reused"], "X-CutQueue-Encoded": job["encoded"],
            "X-CutQueue-Revision": job["revision_id"],
        })

    def reply_render_plan(self, clips, profile):
        try:
            plan = self.server.project.cache_plan(clips, profile=profile)
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
            self.log_error("Cache check failed: %s", error)
            self.reply_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "Could not check the cache. Check the server log."})
            return
        self.reply_json(HTTPStatus.OK, plan)

    def control_job(self, job_id, action):
        if self.headers.get_content_type() != "application/json":
            self.reply_json(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, {"error": "Send an application/json request."})
            return
        try:
            worker = self.server.worker
            if action == "cancel":
                job = worker.cancel(job_id)
                status = HTTPStatus.OK
            else:
                job = worker.retry(job_id)
                status = HTTPStatus.ACCEPTED
        except LookupError as error:
            self.reply_json(HTTPStatus.NOT_FOUND, {"error": str(error)})
            return
        except ValueError as error:
            self.reply_json(HTTPStatus.CONFLICT, {"error": str(error)})
            return
        except (RuntimeError, sqlite3.Error) as error:
            self.log_error("Render job update failed: %s", error)
            self.reply_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "Could not update the render job."})
            return
        self.reply_json(status, job)


class EditorServer(ThreadingHTTPServer):
    def __init__(self, address, workspace: Path, *, cache_budget_bytes: int | None = None):
        self.worker = None
        self.project = Project(workspace, cache_budget_bytes=cache_budget_bytes)
        super().__init__(address, EditorHandler)
        try:
            self.worker = RenderWorker(self.project)
        except BaseException:
            super().server_close()
            raise

    def server_close(self):
        super().server_close()
        if self.worker is not None:
            self.worker.close()
            self.worker = None

    def sources(self):
        return DEMO_SOURCES | self.project.media.sources()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=3000)
    parser.add_argument("--project-dir", type=Path, default=Path(".cutqueue-project"), help="store media, cache, and revisions here")
    parser.add_argument("--cache-budget-mib", type=int, help="maximum retained segment cache size between renders")
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.error("--port must be between 0 and 65535")
    if args.cache_budget_mib is not None and args.cache_budget_mib < 0:
        parser.error("--cache-budget-mib must be nonnegative")
    budget = args.cache_budget_mib * 1024 ** 2 if args.cache_budget_mib is not None else None

    try:
        with EditorServer(("127.0.0.1", args.port), args.project_dir, cache_budget_bytes=budget) as server:
            print(f"CutQueue editor at http://127.0.0.1:{server.server_port}", flush=True)
            print(f"Project directory {server.project.directory}", flush=True)
            server.serve_forever()
    except KeyboardInterrupt:
        pass
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as error:
        parser.exit(1, f"cutqueue editor: {error}\n")


if __name__ == "__main__":
    main()
