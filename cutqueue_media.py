"""Import local MP4 and MOV files into a project's source catalog."""

from contextlib import closing
from decimal import Decimal, InvalidOperation
import hashlib
import json
from pathlib import Path
import sqlite3
from typing import BinaryIO

from cutqueue import DEFAULT_PROFILE, FPS, VIDEO_ONLY, ffmpeg, run, temporary_path, time_to_frame


MAX_MEDIA_BYTES = 256 * 1024 * 1024
MOV_INPUT = ("-protocol_whitelist", "file", "-f", "mov", "-enable_drefs", "0")


def probe_duration(path: Path) -> float:
    probe = json.loads(run(
        "ffprobe", "-v", "error", *MOV_INPUT, "-select_streams", "v:0",
        "-show_entries", "stream=duration:stream_disposition=attached_pic", "-of", "json", str(path),
    ))
    streams = probe.get("streams", [])
    if not streams or streams[0].get("disposition", {}).get("attached_pic"):
        raise ValueError("Choose a file containing a video track.")
    try:
        duration = Decimal(streams[0]["duration"])
    except (KeyError, InvalidOperation) as error:
        raise ValueError("Could not determine the video track duration.") from error
    if not duration.is_finite() or duration <= 0 or time_to_frame(duration) == 0:
        raise ValueError("The video must contain at least one preview frame.")
    return round(time_to_frame(duration) / FPS, 6)


class MediaLibrary:
    def __init__(self, directory: Path, database_path: Path):
        self.directory = directory
        self.database_path = database_path
        with closing(sqlite3.connect(self.database_path)) as database, database:
            database.execute("""
                CREATE TABLE IF NOT EXISTS media (
                    source TEXT PRIMARY KEY,
                    label TEXT NOT NULL,
                    duration REAL NOT NULL,
                    thumbnail BLOB NOT NULL
                )
            """)

    @staticmethod
    def describe(source: str, label: str, duration: float) -> dict:
        return {"label": label, "duration": duration, "thumbnail": f"/api/sources/{source}/thumbnail.jpg"}

    def sources(self) -> dict:
        with closing(sqlite3.connect(self.database_path)) as database:
            rows = database.execute("SELECT source, label, duration FROM media ORDER BY label, source")
            return {source: self.describe(source, label, duration) for source, label, duration in rows}

    def thumbnail(self, source: str) -> bytes | None:
        with closing(sqlite3.connect(self.database_path)) as database:
            row = database.execute("SELECT thumbnail FROM media WHERE source = ?", (source,)).fetchone()
            return row[0] if row else None

    def import_video(self, filename: str, size: int, body: BinaryIO) -> tuple[str, dict, bool]:
        if not 0 < size <= MAX_MEDIA_BYTES:
            raise ValueError("Choose a video up to 256 MiB.")
        if not filename.isprintable() or len(filename) > 255 or "/" in filename or "\\" in filename:
            raise ValueError("Choose a video with a valid filename.")
        if Path(filename).suffix.lower() not in {".mp4", ".mov"}:
            raise ValueError("Choose an MP4 or MOV video.")

        with temporary_path(self.directory, ".upload") as staged:
            digest = hashlib.sha256()
            with staged.open("wb") as file:
                while size:
                    chunk = body.read(min(size, 1024 * 1024))
                    if not chunk:
                        raise ValueError("The upload ended before the video was received.")
                    file.write(chunk)
                    digest.update(chunk)
                    size -= len(chunk)

            source = f"media-{digest.hexdigest()}.mp4"
            destination = self.directory / source
            with closing(sqlite3.connect(self.database_path)) as database, database:
                existing = database.execute("SELECT label, duration FROM media WHERE source = ?", (source,)).fetchone()
                if existing and destination.is_file():
                    return source, self.describe(source, *existing), False
                try:
                    duration = probe_duration(staged)
                    with temporary_path(self.directory, ".jpg") as still:
                        ffmpeg(
                            "-y", *MOV_INPUT, "-i", str(staged), *VIDEO_ONLY,
                            "-vf", f"{DEFAULT_PROFILE.video_filter},scale=160:90", "-frames:v", "1", "-threads:v", "1",
                            "-q:v", "4", "-update", "1", str(still),
                        )
                        thumbnail = still.read_bytes()
                except RuntimeError as error:
                    raise ValueError("Could not read the video. Choose a playable MP4 or MOV file.") from error
                if not thumbnail:
                    raise ValueError("The video track has no readable frames.")

                # Publish the validated bytes before making the catalog row visible.
                # Recheck under a write transaction for simultaneous copies of the same file.
                database.execute("BEGIN IMMEDIATE")
                existing = database.execute("SELECT label, duration FROM media WHERE source = ?", (source,)).fetchone()
                if existing:
                    if not destination.is_file():
                        staged.replace(destination)
                    return source, self.describe(source, *existing), False
                staged.replace(destination)
                database.execute("INSERT INTO media VALUES (?, ?, ?, ?)", (source, filename, duration, thumbnail))
                return source, self.describe(source, filename, duration), True
