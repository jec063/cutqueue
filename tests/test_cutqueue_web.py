from http import HTTPStatus
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from cutqueue import generate_demo
from cutqueue_web import EditorServer


class EditorTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="cutqueue-editor-test-")
        self.addCleanup(directory.cleanup)
        self.workspace = Path(directory.name)
        generate_demo(self.workspace)
        server = EditorServer(("127.0.0.1", 0), self.workspace)
        self.addCleanup(server.server_close)
        thread = Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.base_url = f"http://127.0.0.1:{server.server_port}"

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
        for clips, counts in cases:
            with self.request("/api/render", {"clips": clips}) as response:
                self.assertEqual(response.headers.get_content_type(), "video/mp4")
                self.assertEqual((response.headers["X-CutQueue-Reused"], response.headers["X-CutQueue-Encoded"]), counts)
                self.assertEqual(response.read(8)[4:], b"ftyp")
        self.assertEqual(len(list((self.workspace / "cache").iterdir())), 4)
        self.assertEqual(list(self.workspace.glob(".cutqueue-*")), [])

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


if __name__ == "__main__":
    unittest.main()
