"""Serve CutQueue's local editor for the three demo clips."""

import argparse
from decimal import Decimal, DecimalException
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock

from cutqueue import DEMO_COLORS, DEMO_DURATION, generate_demo, render, temporary_path, time_to_frame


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


def validate_edit(body: bytes) -> None:
    try:
        document = json.loads(body.decode("utf-8"), parse_float=Decimal, parse_int=Decimal)
    except (ValueError, DecimalException, RecursionError) as error:
        raise ValueError("Send a valid JSON edit list.") from error
    clips = document.get("clips") if isinstance(document, dict) else None
    if not isinstance(clips, list) or not 1 <= len(clips) <= MAX_CLIPS:
        raise ValueError(f"Add between 1 and {MAX_CLIPS} clips to the timeline.")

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
        if self.path == "/api/demo":
            self.reply_json(HTTPStatus.OK, self.server.demo)
        elif self.path in ROUTES:
            asset, content_type = ROUTES[self.path]
            self.reply(HTTPStatus.OK, content_type, (ASSETS / asset).read_bytes())
        else:
            self.reply_json(HTTPStatus.NOT_FOUND, {"error": "Page not found."})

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
            validate_edit(body)
        except ValueError as error:
            self.reply_json(HTTPStatus.BAD_REQUEST, {"error": str(error)})
            return

        try:
            preview, counts = self.server.render_preview(body)
        except (OSError, ValueError, RuntimeError) as error:
            self.log_error("Render failed: %s", error)
            self.reply_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "Render failed. Check the server log."})
            return
        self.reply(HTTPStatus.OK, "video/mp4", preview, {
            "X-CutQueue-Reused": counts["reused"], "X-CutQueue-Encoded": counts["encoded"],
        })


class EditorServer(ThreadingHTTPServer):
    def __init__(self, address, workspace: Path):
        self.workspace = workspace
        self.render_lock = Lock()
        self.demo = {
            "sources": DEMO_SOURCES,
            "clips": json.loads((workspace / "abc.json").read_text(encoding="utf-8"))["clips"],
            "maxClips": MAX_CLIPS,
        }
        super().__init__(address, EditorHandler)

    def render_preview(self, body: bytes) -> tuple[bytes, dict[str, int]]:
        with (
            self.render_lock,
            temporary_path(self.workspace, ".json") as edit,
            temporary_path(self.workspace, ".mp4") as output,
        ):
            edit.write_bytes(body)
            counts = render(edit, output, self.workspace / "cache")
            return output.read_bytes(), counts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=3000)
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.error("--port must be between 0 and 65535")

    try:
        with TemporaryDirectory(prefix="cutqueue-editor-") as directory:
            workspace = Path(directory)
            generate_demo(workspace)
            with EditorServer(("127.0.0.1", args.port), workspace) as server:
                print(f"CutQueue editor at http://127.0.0.1:{server.server_port}", flush=True)
                server.serve_forever()
    except KeyboardInterrupt:
        pass
    except (OSError, RuntimeError, ValueError) as error:
        parser.exit(1, f"cutqueue editor: {error}\n")


if __name__ == "__main__":
    main()
