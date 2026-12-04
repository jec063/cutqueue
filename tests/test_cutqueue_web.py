from contextlib import contextmanager
from http import HTTPStatus
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from cutqueue_web import EditorServer


@contextmanager
def running_editor(workspace):
    with EditorServer(("127.0.0.1", 0), workspace) as server:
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
            self.assertIn(b"Render preview", response.read())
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
        self.assertEqual(revisions[0], {"id": 3, "clips": cases[2][0], "reused": 2, "encoded": 1})
        self.assertEqual(len(list((self.workspace / "cache").iterdir())), 4)
        self.assertEqual(list(self.workspace.rglob(".cutqueue-*")), [])

    def test_invalid_edits_cannot_render_files_or_create_cache(self):
        cases = (
            ({"source": "../A.mp4", "start": 0, "end": 1}, "demo sources"),
            ({"source": "A.mp4", "start": 2, "end": 1}, "at least one frame"),
            ({"source": "A.mp4", "start": 0, "end": 4}, "at least one frame"),
            ({"source": "A.mp4", "start": True, "end": 1}, "numeric trim times"),
        )
        for clip, message in cases:
            with self.subTest(clip=clip):
                with self.assertRaises(HTTPError) as caught:
                    self.request("/api/render", {"clips": [clip]})
                with caught.exception as response:
                    self.assertEqual(response.code, HTTPStatus.BAD_REQUEST)
                    self.assertIn(message, json.load(response)["error"])
        self.assertFalse((self.workspace / "cache").exists())
        with self.request("/api/revisions") as response:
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
                segments = {path.name: path.stat().st_mtime_ns for path in (project / "cache").iterdir()}

            with running_editor(project) as self.base_url:
                with self.request("/api/revisions") as response:
                    self.assertEqual(json.load(response), [{"id": 1, "clips": [a, b, c], "reused": 0, "encoded": 3}])
                with self.request("/api/revisions/1/preview.mp4") as response:
                    self.assertEqual(response.headers.get_content_type(), "video/mp4")
                    self.assertEqual(response.read(), original)
                with self.assertRaises(HTTPError) as caught:
                    self.request("/api/revisions/2/preview.mp4")
                with caught.exception as response:
                    self.assertEqual(response.code, HTTPStatus.NOT_FOUND)

                with self.request("/api/render", {"clips": [c, a, b]}) as response:
                    self.assertEqual(response.headers["X-CutQueue-Revision"], "2")
                    self.assertEqual(response.headers["X-CutQueue-Reused"], "3")
                    self.assertEqual(response.headers["X-CutQueue-Encoded"], "0")
                    response.read()
                self.assertEqual(
                    {path.name: path.stat().st_mtime_ns for path in (project / "cache").iterdir()}, segments,
                )


if __name__ == "__main__":
    unittest.main()
