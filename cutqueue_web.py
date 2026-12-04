"""Serve CutQueue's local editor for the three demo clips."""

import argparse
from decimal import Decimal, DecimalException
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import sqlite3

from cutqueue import DEMO_COLORS, DEMO_DURATION, time_to_frame
from cutqueue_project import Project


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


def validate_edit(body: bytes) -> list[dict]:
    try:
        document = json.loads(body.decode("utf-8"), parse_float=Decimal, parse_int=Decimal)
    except (ValueError, DecimalException, RecursionError) as error:
        raise ValueError("Send a valid JSON edit list.") from error
    clips = document.get("clips") if isinstance(document, dict) else None
    if not isinstance(clips, list) or not 1 <= len(clips) <= MAX_CLIPS:
        raise ValueError(f"Add between 1 and {MAX_CLIPS} clips to the timeline.")

    validated = []
    for index, clip in enumerate(clips, start=1):
        source = clip.get("source") if isinstance(clip, dict) else None
        if not isinstance(source, str) or source not in DEMO_SOURCES:
            raise ValueError(f"Clip {index} must use one of the demo sources.")
        start, end = clip.get("start"), clip.get("end")
        if not all(
            isinstance(time, Decimal) and time.is_finite() and -6 <= time.as_tuple().exponent <= 6
            for time in (start, end)
        ):
            raise ValueError(f"Clip {index} needs numeric trim times with up to six decimal places.")
        if not 0 <= start < end <= DEMO_DURATION or time_to_frame(start) == time_to_frame(end):
            raise ValueError(f"Clip {index} must span at least one frame between 0 and {DEMO_DURATION} seconds.")
        validated.append({"source": source, "start": float(start), "end": float(end)})
    return validated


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

    def reply_json(self, status, data):
        self.reply(status, "application/json", json.dumps(data).encode("utf-8"))

    def do_GET(self):
        preview_route = SAVED_PREVIEW.fullmatch(self.path)
        if self.path == "/api/demo":
            self.reply_json(HTTPStatus.OK, self.server.demo)
        elif self.path in ROUTES:
            asset, content_type = ROUTES[self.path]
            self.reply(HTTPStatus.OK, content_type, (ASSETS / asset).read_bytes())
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
        else:
            self.reply_json(HTTPStatus.NOT_FOUND, {"error": "Page not found."})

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

    def do_POST(self):
        if self.path != "/api/render":
            self.reply_json(HTTPStatus.NOT_FOUND, {"error": "Page not found."})
            return
        if self.headers.get_content_type() != "application/json":
            self.reply_json(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, {"error": "Send an application/json edit list."})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if not 1 <= length <= MAX_EDIT_BYTES:
            self.reply_json(HTTPStatus.BAD_REQUEST, {"error": "Missing or oversized edit list."})
            return

        body = self.rfile.read(length)
        try:
            clips = validate_edit(body)
        except ValueError as error:
            self.reply_json(HTTPStatus.BAD_REQUEST, {"error": str(error)})
            return

        try:
            preview, counts, revision_id = self.server.project.render_preview(clips)
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
            self.log_error("Render failed: %s", error)
            self.reply_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "Render failed. Check the server log."})
            return
        self.reply(HTTPStatus.OK, "video/mp4", preview, {
            "X-CutQueue-Reused": counts["reused"], "X-CutQueue-Encoded": counts["encoded"],
            "X-CutQueue-Revision": revision_id,
        })


class EditorServer(ThreadingHTTPServer):
    def __init__(self, address, workspace: Path):
        self.project = Project(workspace)
        self.demo = {
            "sources": DEMO_SOURCES,
            "clips": self.project.initial_clips,
            "maxClips": MAX_CLIPS,
        }
        super().__init__(address, EditorHandler)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=3000)
    parser.add_argument("--project-dir", type=Path, default=Path(".cutqueue-project"), help="store demo media, cache, and revisions here")
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.error("--port must be between 0 and 65535")

    try:
        with EditorServer(("127.0.0.1", args.port), args.project_dir) as server:
            print(f"CutQueue editor at http://127.0.0.1:{server.server_port}", flush=True)
            print(f"Project directory {server.project.directory}", flush=True)
            server.serve_forever()
    except KeyboardInterrupt:
        pass
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as error:
        parser.exit(1, f"cutqueue editor: {error}\n")


if __name__ == "__main__":
    main()
