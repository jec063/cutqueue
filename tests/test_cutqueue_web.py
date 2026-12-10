from contextlib import closing, contextmanager
from http import HTTPStatus
import json
from pathlib import Path
import subprocess
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic, sleep
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from cutqueue import encode_segment, render_with_diagnostics
from cutqueue_project import Project
from cutqueue_web import EditorServer


@contextmanager
def running_editor(workspace, *, cache_budget_bytes=None):
    with EditorServer(("127.0.0.1", 0), workspace, cache_budget_bytes=cache_budget_bytes) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


class EditorTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="cutqueue-editor-test-")
        self.addCleanup(directory.cleanup)
        self.workspace = Path(directory.name)
        self.base_url = self.enterContext(running_editor(self.workspace))

    def request(self, path, edit=None):
        body = json.dumps(edit).encode() if edit is not None else None
        headers = {"Content-Type": "application/json"} if body else {}
        return urlopen(Request(self.base_url + path, data=body, headers=headers), timeout=10)

    def test_editor_renders_each_revision_with_shared_cache(self):
        with self.request("/") as response:
            self.assertIn(b"Queue preview", response.read())
        with self.request("/api/demo") as response:
            demo = json.load(response)
        a, b, c = demo["clips"]
        cases = (
            ([a, b, c], ("0", "3")),
            ([c, a, b], ("3", "0")),
            ([c, a, {**b, "end": 1.5}], ("2", "1")),
        )
        for revision, (clips, counts) in enumerate(cases, start=1):
            with self.request("/api/render", {"clips": clips}) as response:
                self.assertEqual(response.headers.get_content_type(), "video/mp4")
                self.assertEqual((response.headers["X-CutQueue-Reused"], response.headers["X-CutQueue-Encoded"]), counts)
                self.assertEqual(response.headers["X-CutQueue-Revision"], str(revision))
                self.assertEqual(response.read()[4:8], b"ftyp")
        with self.request("/api/revisions") as response:
            revisions = json.load(response)
        self.assertEqual([revision["id"] for revision in revisions], [3, 2, 1])
        diagnostics = revisions[0].pop("diagnostics")
        self.assertEqual((diagnostics["reused_frames"], diagnostics["encoded_frames"]), (90, 30))
        self.assertEqual(revisions[0], {"id": 3, "clips": cases[2][0], "reused": 2, "encoded": 1})
        self.assertEqual(len(list((self.workspace / "cache").iterdir())), 4)
        self.assertEqual(list(self.workspace.rglob(".cutqueue-*")), [])

        cache = {path.name: path.stat().st_mtime_ns for path in (self.workspace / "cache").iterdir()}
        with self.request("/api/revision-diff?from=1&to=2") as response:
            reorder = json.load(response)
            self.assertEqual((reorder["counts"]["moved"], reorder["matching_frames"]), (1, 135))
            self.assertEqual(reorder["rows"][0]["before"]["position"], 3)
            self.assertEqual(reorder["rows"][0]["after"]["position"], 1)
        with self.request("/api/revision-diff?from=2&to=3") as response:
            trim = json.load(response)
            self.assertEqual((trim["counts"]["retrimmed"], trim["matching_frames"]), (1, 90))
            self.assertEqual(trim["rows"][2]["after"]["end"], 1.5)
        for query, status in (("from=1&to=999", HTTPStatus.NOT_FOUND), ("from=1&from=2&to=x", HTTPStatus.BAD_REQUEST)):
            with self.assertRaises(HTTPError) as caught:
                self.request(f"/api/revision-diff?{query}")
            self.assertEqual(caught.exception.code, status)
            caught.exception.close()
        self.assertEqual({path.name: path.stat().st_mtime_ns for path in (self.workspace / "cache").iterdir()}, cache)
        with self.request("/api/jobs") as response:
            self.assertEqual(len(json.load(response)), 3)

    def submit_job(self, clips, **options):
        with self.request("/api/jobs", {"clips": clips, **options}) as response:
            self.assertEqual(response.status, HTTPStatus.ACCEPTED)
            job = json.load(response)
            self.assertEqual(job["status"], "queued")
            self.assertEqual(response.headers["Location"], f'/api/jobs/{job["id"]}')
            return job["id"]

    def test_cache_check_reports_each_placement_without_creating_a_job_or_cache(self):
        with self.request("/api/demo") as response:
            a, b, c = json.load(response)["clips"]
        edit = {"clips": [a, a, c]}
        with self.request("/api/render-plan", edit) as response:
            self.assertEqual(json.load(response), {
                "reused": 1, "encoded": 2, "reused_frames": 45, "encoded_frames": 90,
                "segments": [
                    {"status": "encode", "frames": 45}, {"status": "reuse_in_render", "frames": 45},
                    {"status": "encode", "frames": 45},
                ],
            })
        self.assertFalse((self.workspace / "cache").exists())
        self.assertEqual(list(self.workspace.rglob(".cutqueue-*")), [])
        for path in ("/api/jobs", "/api/revisions"):
            with self.request(path) as response:
                self.assertEqual(json.load(response), [])

        result = self.wait_for_job(self.submit_job([a, b, c]))
        self.assertEqual(result["status"], "succeeded")
        segments = {path.name: path.stat().st_mtime_ns for path in (self.workspace / "cache").iterdir()}
        with self.request("/api/render-plan", {"clips": [c, a, {**b, "end": 1.5}]}) as response:
            self.assertEqual(json.load(response), {
                "reused": 2, "encoded": 1, "reused_frames": 90, "encoded_frames": 30,
                "segments": [
                    {"status": "cached", "frames": 45}, {"status": "cached", "frames": 45},
                    {"status": "encode", "frames": 30},
                ],
            })
        self.assertEqual({path.name: path.stat().st_mtime_ns for path in (self.workspace / "cache").iterdir()}, segments)

    def test_zero_cache_budget_keeps_segments_through_assembly_and_saved_previews_after_eviction(self):
        with TemporaryDirectory(prefix="cutqueue-budget-editor-") as directory:
            project = Path(directory)
            with running_editor(project, cache_budget_bytes=0) as self.base_url:
                with self.request("/api/demo") as response:
                    a = json.load(response)["clips"][0]
                clips = [a, a, a]
                first = self.wait_for_job(self.submit_job(clips))
                self.assertEqual((first["status"], first["reused"], first["encoded"]), ("succeeded", 2, 1))
                with self.request("/api/cache") as response:
                    self.assertEqual(json.load(response), {"segments": 0, "bytes": 0, "budget_bytes": 0})
                self.assertEqual(list((project / "cache").glob("*.mp4")), [])
                with self.request("/api/revisions/1/preview.mp4") as response:
                    saved = project / "evicted-preview.mp4"
                    saved.write_bytes(response.read())
                probe = subprocess.check_output((
                    "ffprobe", "-v", "error", "-show_entries", "stream=nb_frames", "-of", "json", str(saved),
                ))
                self.assertEqual(json.loads(probe)["streams"][0]["nb_frames"], "135")

                second = self.wait_for_job(self.submit_job(clips))
                self.assertEqual((second["status"], second["reused"], second["encoded"]), ("succeeded", 2, 1))
                with self.request("/api/revisions/1/preview.mp4") as response:
                    self.assertEqual(response.read(), saved.read_bytes())
                self.assertEqual(list((project / "cache").glob("*.mp4")), [])
                with self.request("/api/revision-diff?from=1&to=2") as response:
                    comparison = json.load(response)
                    self.assertEqual((comparison["counts"]["unchanged"], comparison["matching_frames"]), (3, 135))

    def job(self, job_id):
        with self.request(f"/api/jobs/{job_id}") as response:
            return json.load(response)

    def control_job(self, job_id, action, expected_status=HTTPStatus.OK):
        with self.request(f"/api/jobs/{job_id}/{action}", {}) as response:
            self.assertEqual(response.status, expected_status)
            return json.load(response)

    def wait_for_job(self, job_id):
        deadline = monotonic() + 10
        while monotonic() < deadline:
            job = self.job(job_id)
            if job["status"] in {"succeeded", "failed", "cancelled"}:
                return job
            sleep(0.1)
        self.fail(f"Job {job_id} did not finish")

    def test_queue_accepts_new_edits_during_a_render_and_keeps_submission_order(self):
        started = Event()
        release = Event()

        def blocked_render(*args, **kwargs):
            started.set()
            if not release.wait(10):
                raise RuntimeError("Test did not release the renderer")
            return render_with_diagnostics(*args, **kwargs)

        with self.request("/api/demo") as response:
            a, b, c = json.load(response)["clips"]
        with patch("cutqueue_project.render_with_diagnostics", side_effect=blocked_render):
            try:
                first = self.submit_job([a, b, c])
                self.assertTrue(started.wait(5))
                second = self.submit_job([c, a, b])
                with self.request("/api/jobs") as response:
                    self.assertEqual(
                        [(job["id"], job["status"]) for job in json.load(response)],
                        [(second, "queued"), (first, "running")],
                    )
                with self.request("/api/revisions") as response:
                    self.assertEqual(json.load(response), [])
            finally:
                release.set()
            second_result = self.wait_for_job(second)
        first_result = self.job(first)
        self.assertEqual(first_result, {
            "id": first, "status": "succeeded", "revision_id": 1, "reused": 0, "encoded": 3, "error": None, "retry_of": None,
        })
        self.assertEqual(second_result, {
            "id": second, "status": "succeeded", "revision_id": 2, "reused": 3, "encoded": 0, "error": None, "retry_of": None,
        })
        with self.request("/api/revisions") as response:
            self.assertEqual([revision["clips"] for revision in json.load(response)], [[c, a, b], [a, b, c]])

    def test_failed_job_does_not_save_a_revision_or_stop_the_worker(self):
        with self.request("/api/demo") as response:
            clips = json.load(response)["clips"]
        with patch("cutqueue_project.render_with_diagnostics", side_effect=RuntimeError("simulated FFmpeg failure")):
            with self.assertLogs("cutqueue_worker", level="ERROR"):
                failure = self.wait_for_job(self.submit_job(clips))
        self.assertEqual(failure["status"], "failed")
        self.assertIsNone(failure["revision_id"])
        self.assertIn("Render failed", failure["error"])
        attempt = self.control_job(failure["id"], "retry", HTTPStatus.ACCEPTED)
        success = self.wait_for_job(attempt["id"])
        self.assertEqual(success["retry_of"], failure["id"])
        self.assertEqual((success["status"], success["revision_id"], success["encoded"]), ("succeeded", 1, 3))
        self.assertEqual(self.job(failure["id"]), failure)

    def test_review_profile_is_planned_and_restored_when_a_job_is_retried(self):
        with self.request("/api/demo") as response:
            demo = json.load(response)
        self.assertEqual(demo["defaultProfile"], "quick")
        self.assertEqual(demo["profiles"]["review"], {"label": "Review", "width": 640, "height": 360})
        clips = [demo["clips"][0]]
        first = self.wait_for_job(self.submit_job(clips))
        self.assertEqual(first["status"], "succeeded")
        with self.request("/api/render-plan", {"clips": clips, "profile": "review"}) as response:
            self.assertEqual(json.load(response)["encoded_frames"], 45)
        with self.assertRaises(HTTPError) as caught:
            self.request("/api/jobs", {"clips": clips, "profile": "unknown"})
        self.assertEqual(caught.exception.code, HTTPStatus.BAD_REQUEST)
        caught.exception.close()

        with patch("cutqueue_project.render_with_diagnostics", side_effect=RuntimeError("simulated FFmpeg failure")):
            with self.assertLogs("cutqueue_worker", level="ERROR"):
                failure = self.wait_for_job(self.submit_job(clips, profile="review"))
        self.assertEqual(failure["status"], "failed")
        retry = self.control_job(failure["id"], "retry", HTTPStatus.ACCEPTED)
        success = self.wait_for_job(retry["id"])
        self.assertEqual((success["status"], success["encoded"], success["retry_of"]), ("succeeded", 1, failure["id"]))
        with self.request("/api/revisions") as response:
            self.assertEqual(json.load(response)[0]["profile"], "review")
        with self.request(f'/api/revision-diff?from=1&to={success["revision_id"]}') as response:
            diff = json.load(response)
            self.assertEqual((diff["before_profile"], diff["after_profile"], diff["matching_frames"]), ("quick", "review", 0))
        with self.request(f'/api/revisions/{success["revision_id"]}/preview.mp4') as response:
            preview = self.workspace / "review.mp4"
            preview.write_bytes(response.read())
        probe = subprocess.check_output((
            "ffprobe", "-v", "error", "-show_entries", "stream=width,height", "-of", "json", str(preview),
        ))
        self.assertEqual(json.loads(probe)["streams"], [{"width": 640, "height": 360}])

    def test_cancel_queued_and_running_jobs_then_retry_the_original_cut_once(self):
        started = Event()
        release = Event()

        def blocked_encode(*args, **kwargs):
            started.set()
            if not release.wait(10):
                raise RuntimeError("Test did not release the encoder")
            return encode_segment(*args, **kwargs)

        with self.request("/api/demo") as response:
            a, b, c = json.load(response)["clips"]
        with patch("cutqueue.encode_segment", side_effect=blocked_encode) as encoder:
            try:
                running = self.submit_job([a, b, c])
                self.assertTrue(started.wait(5))
                queued = self.submit_job([c])
                self.assertEqual(self.control_job(queued, "cancel")["status"], "cancelled")
                self.assertEqual(self.control_job(running, "cancel")["status"], "cancelling")
            finally:
                release.set()
            self.assertEqual(self.wait_for_job(running)["status"], "cancelled")
            encoder.assert_called_once()
        self.assertEqual(self.control_job(running, "cancel")["status"], "cancelled")
        self.assertEqual(self.job(queued)["status"], "cancelled")
        with self.request("/api/revisions") as response:
            self.assertEqual(json.load(response), [])
        self.assertEqual(len(list((self.workspace / "cache").glob("*.mp4"))), 1)
        self.assertEqual(list(self.workspace.rglob(".cutqueue-*")), [])

        retry = self.control_job(running, "retry", HTTPStatus.ACCEPTED)
        self.assertEqual(self.control_job(running, "retry", HTTPStatus.ACCEPTED)["id"], retry["id"])
        result = self.wait_for_job(retry["id"])
        self.assertEqual((result["status"], result["reused"], result["encoded"], result["retry_of"]),
                         ("succeeded", 1, 2, running))
        with self.request("/api/revisions") as response:
            self.assertEqual([revision["clips"] for revision in json.load(response)], [[a, b, c]])
        for action in ("cancel", "retry"):
            with self.assertRaises(HTTPError) as caught:
                self.control_job(retry["id"], action)
            self.assertEqual(caught.exception.code, HTTPStatus.CONFLICT)
            caught.exception.close()

    def test_cancellation_at_publication_leaves_no_revision(self):
        rendered = Event()
        release = Event()

        def block_before_save(*args, **kwargs):
            result = render_with_diagnostics(*args, **kwargs)
            rendered.set()
            if not release.wait(10):
                raise RuntimeError("Test did not release the renderer")
            return result

        with self.request("/api/demo") as response:
            clips = json.load(response)["clips"]
        with patch("cutqueue_project.render_with_diagnostics", side_effect=block_before_save):
            try:
                job = self.submit_job(clips)
                self.assertTrue(rendered.wait(5))
                self.assertEqual(self.control_job(job, "cancel")["status"], "cancelling")
            finally:
                release.set()
            self.assertEqual(self.wait_for_job(job)["status"], "cancelled")
        with self.request("/api/revisions") as response:
            self.assertEqual(json.load(response), [])

    def test_second_worker_cannot_claim_jobs_in_the_same_project(self):
        with self.assertRaisesRegex(RuntimeError, "already has a running render worker"):
            with EditorServer(("127.0.0.1", 0), self.workspace):
                pass

    def test_invalid_edits_cannot_render_files_or_create_cache(self):
        cases = (
            ({"source": "../A.mp4", "start": 0, "end": 1}, "media library"),
            ({"source": "A.mp4", "start": 2, "end": 1}, "at least one frame"),
            ({"source": "A.mp4", "start": 0, "end": 4}, "at least one frame"),
            ({"source": "A.mp4", "start": True, "end": 1}, "numeric trim times"),
        )
        for clip, message in cases:
            with self.subTest(clip=clip):
                with self.assertRaises(HTTPError) as caught:
                    self.request("/api/jobs", {"clips": [clip]})
                with caught.exception as response:
                    self.assertEqual(response.code, HTTPStatus.BAD_REQUEST)
                    self.assertIn(message, json.load(response)["error"])
        self.assertFalse((self.workspace / "cache").exists())
        with self.request("/api/revisions") as response:
            self.assertEqual(json.load(response), [])
        with self.request("/api/jobs") as response:
            self.assertEqual(json.load(response), [])

    def test_revision_and_segment_cache_survive_server_restart(self):
        with TemporaryDirectory(prefix="cutqueue-editor-restart-") as directory:
            project = Path(directory)
            with running_editor(project) as self.base_url:
                with self.request("/api/demo") as response:
                    a, b, c = json.load(response)["clips"]
                with self.request("/api/render", {"clips": [a, b, c]}) as response:
                    self.assertEqual(response.headers["X-CutQueue-Revision"], "1")
                    original = response.read()
                with self.request("/api/revisions") as response:
                    saved_revision = json.load(response)[0]
                segments = {path.name: path.stat().st_mtime_ns for path in (project / "cache").iterdir()}

            # Simulate the database state left by a process that exits mid-render.
            offline = Project(project)
            interrupted = offline.enqueue([c, a, b])
            self.assertEqual(offline.claim_job()[0], interrupted)
            next_job = offline.enqueue([a, b, c])

            with running_editor(project) as self.base_url:
                with self.request("/api/revisions/1/preview.mp4") as response:
                    self.assertEqual(response.headers.get_content_type(), "video/mp4")
                    self.assertEqual(response.read(), original)
                with self.assertRaises(HTTPError) as caught:
                    self.request("/api/revisions/999/preview.mp4")
                with caught.exception as response:
                    self.assertEqual(response.code, HTTPStatus.NOT_FOUND)

                later = self.wait_for_job(next_job)
                resumed = self.job(interrupted)
                self.assertEqual((resumed["status"], resumed["revision_id"], resumed["reused"], resumed["encoded"]),
                                 ("succeeded", 2, 3, 0))
                self.assertEqual((later["status"], later["revision_id"]), ("succeeded", 3))
                with self.request("/api/revisions") as response:
                    self.assertEqual(json.load(response)[-1], saved_revision)
                self.assertEqual(
                    {path.name: path.stat().st_mtime_ns for path in (project / "cache").iterdir()}, segments,
                )

            stopping = offline.enqueue([a, b, c])
            self.assertEqual(offline.claim_job()[0], stopping)
            self.assertEqual(offline.cancel_job(stopping)["status"], "cancelling")
            with running_editor(project) as self.base_url:
                self.assertEqual(self.job(stopping)["status"], "cancelled")
                with self.request("/api/revisions") as response:
                    self.assertEqual(len(json.load(response)), 3)

    def test_older_revision_remains_playable_after_diagnostics_schema_is_added(self):
        with TemporaryDirectory(prefix="cutqueue-editor-upgrade-") as directory:
            project = Path(directory)
            original = (self.workspace / "sources" / "A.mp4").read_bytes()
            clips = [{"source": "A.mp4", "start": 0, "end": 3}]
            with closing(sqlite3.connect(project / "revisions.sqlite3")) as database, database:
                database.execute("""
                    CREATE TABLE revisions (
                        id INTEGER PRIMARY KEY, edit_json TEXT NOT NULL, reused INTEGER NOT NULL,
                        encoded INTEGER NOT NULL, preview BLOB NOT NULL
                    )
                """)
                database.execute("INSERT INTO revisions VALUES (1, ?, 0, 1, ?)", (json.dumps({"clips": clips}), original))
                database.execute("""
                    CREATE TABLE jobs (
                        id INTEGER PRIMARY KEY, edit_json TEXT NOT NULL,
                        status TEXT NOT NULL CHECK (status IN ('queued', 'running', 'succeeded', 'failed')),
                        revision_id INTEGER REFERENCES revisions(id), error TEXT
                    )
                """)
                database.execute("CREATE INDEX jobs_by_status ON jobs(status, id)")
                database.execute("INSERT INTO jobs VALUES (1, ?, 'succeeded', 1, NULL)", (json.dumps({"clips": clips}),))
            with running_editor(project) as self.base_url:
                self.assertEqual((self.job(1)["status"], self.job(1)["revision_id"]), ("succeeded", 1))
                with self.request("/api/revisions") as response:
                    self.assertEqual(json.load(response), [{"id": 1, "clips": clips, "reused": 0, "encoded": 1}])
                with self.request("/api/revisions/1/preview.mp4") as response:
                    self.assertEqual(response.read(), original)
                new = self.wait_for_job(self.submit_job(clips))
                self.assertEqual((new["status"], new["revision_id"]), ("succeeded", 2))
                with self.request("/api/revisions") as response:
                    self.assertEqual(json.load(response)[0]["diagnostics"]["encoded_frames"], 90)

    def upload(self, filename, data):
        query = urlencode({"name": filename})
        request = Request(self.base_url + f"/api/sources?{query}", data, {"Content-Type": "application/octet-stream"})
        return urlopen(request, timeout=10)

    def test_imported_video_survives_restart_and_reuses_normalized_segments(self):
        with TemporaryDirectory(prefix="cutqueue-import-") as directory:
            project = Path(directory) / "project"
            media = Path(directory) / "original.mov"
            subprocess.run((
                "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=yellow:s=640x360:r=24:d=2.25",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=2.5",
                "-c:v", "libx264", "-threads:v", "2", "-c:a", "aac", str(media),
            ), check=True, capture_output=True)
            data = media.read_bytes()
            with running_editor(project) as self.base_url:
                with self.upload("My café clip.MOV", data) as response:
                    self.assertEqual(response.status, HTTPStatus.CREATED)
                    imported = json.load(response)
                source = imported["source"]
                self.assertEqual(imported["details"]["label"], "My café clip.MOV")
                self.assertEqual(imported["details"]["duration"], 2.266667)
                self.assertEqual((project / "sources" / source).read_bytes(), data)
                with self.upload("same contents.mov", data) as response:
                    self.assertEqual(response.status, HTTPStatus.OK)
                    self.assertEqual(json.load(response), imported)
                with self.request(imported["details"]["thumbnail"]) as response:
                    self.assertEqual(response.headers.get_content_type(), "image/jpeg")
                    self.assertTrue(response.read().startswith(b"\xff\xd8"))
                with self.request("/api/demo") as response:
                    a = json.load(response)["clips"][0]
                footage = {"source": source, "start": 0, "end": imported["details"]["duration"]}
                first = self.wait_for_job(self.submit_job([a, footage]))
                self.assertEqual((first["status"], first["encoded"]), ("succeeded", 2))

            with running_editor(project) as self.base_url:
                with self.request("/api/demo") as response:
                    self.assertEqual(json.load(response)["sources"][source], imported["details"])
                with self.request("/api/render-plan", {"clips": [footage, a]}) as response:
                    plan = json.load(response)
                    self.assertEqual((plan["reused_frames"], plan["encoded_frames"]), (113, 0))
                    self.assertEqual([segment["status"] for segment in plan["segments"]], ["cached", "cached"])
                second = self.wait_for_job(self.submit_job([footage, a]))
                self.assertEqual((second["status"], second["reused"], second["encoded"]), ("succeeded", 2, 0))
                third = self.wait_for_job(self.submit_job([{**footage, "end": 1}, a]))
                self.assertEqual((third["status"], third["reused"], third["encoded"]), ("succeeded", 1, 1))
                with self.request(f'/api/revisions/{third["revision_id"]}/preview.mp4') as response:
                    preview = Path(directory) / "preview.mp4"
                    preview.write_bytes(response.read())
                probe = subprocess.check_output((
                    "ffprobe", "-v", "error", "-show_entries", "stream=codec_type,nb_frames", "-of", "json", str(preview),
                ))
                self.assertEqual(json.loads(probe)["streams"], [{"codec_type": "video", "nb_frames": "75"}])

    def test_invalid_imports_leave_no_catalog_entries_or_temporary_files(self):
        for name in ("../sample.mp4", "sample.mkv", "unreadable.mp4"):
            with self.subTest(name=name):
                with self.assertRaises(HTTPError) as caught:
                    self.upload(name, b"invalid movie")
                with caught.exception as response:
                    self.assertEqual(response.code, HTTPStatus.UNPROCESSABLE_ENTITY)
        with self.request("/api/demo") as response:
            self.assertEqual(list(json.load(response)["sources"]), ["A.mp4", "B.mp4", "C.mp4"])
        self.assertEqual(list(self.workspace.rglob(".cutqueue-*")), [])


if __name__ == "__main__":
    unittest.main()
