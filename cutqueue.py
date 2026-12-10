"""Render a silent MP4 timeline from cached, normalized video segments."""

import argparse
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import subprocess
from tempfile import NamedTemporaryFile
from time import perf_counter_ns


FPS = 30
TIMESCALE = 30_000
FRAME_TICKS = TIMESCALE // FPS
ENCODE_OPTIONS = (
    "-c:v", "libx264", "-preset", "fast", "-crf", "20", "-profile:v", "high",
    "-pix_fmt", "yuv420p", "-bf", "0", "-g", str(FPS), "-threads:v", "2",
    "-r", str(FPS), "-fps_mode", "cfr",
)
MP4_OPTIONS = (
    "-video_track_timescale", str(TIMESCALE), "-movie_timescale", str(TIMESCALE),
    "-movflags", "+faststart",
)
VIDEO_ONLY = ("-map", "0:v:0", "-map_metadata", "-1", "-map_chapters", "-1", "-an", "-sn", "-dn")
DEMO_COLORS = {"A": "0xC62828", "B": "0x198754", "C": "0x2455D6"}
DEMO_DURATION = 3


@dataclass(frozen=True)
class PreviewProfile:
    label: str
    width: int
    height: int

    @property
    def video_filter(self) -> str:
        return (
            f"scale=w='max(2,2*trunc(min({self.width},{self.height}*dar)/2))':"
            f"h='max(2,2*trunc(min({self.height},{self.width}/dar)/2))',"
            f"pad={self.width}:{self.height}:(ow-iw)/2:(oh-ih)/2,setsar=1,format=yuv420p"
        )


DEFAULT_PROFILE_NAME = "quick"
PREVIEW_PROFILES = {
    DEFAULT_PROFILE_NAME: PreviewProfile("Quick", 320, 180),
    "review": PreviewProfile("Review", 640, 360),
}
DEFAULT_PROFILE = PREVIEW_PROFILES[DEFAULT_PROFILE_NAME]


def validate_profile(name: object) -> str:
    if not isinstance(name, str) or name not in PREVIEW_PROFILES:
        raise ValueError(f"Preview profile must be one of {', '.join(PREVIEW_PROFILES)}.")
    return name


@dataclass(frozen=True)
class Clip:
    source: Path
    start: Decimal
    end: Decimal

    @property
    def frame_count(self) -> int:
        return time_to_frame(self.end) - time_to_frame(self.start)


@dataclass(frozen=True)
class EditList:
    clips: list[Clip]
    profile: str


def run(*args: str) -> str:
    try:
        return subprocess.run(args, check=True, capture_output=True, text=True).stdout
    except FileNotFoundError as error:
        raise RuntimeError(f"{args[0]} is required on PATH") from error
    except subprocess.CalledProcessError as error:
        raise RuntimeError(f"{args[0]} failed: {error.stderr.strip()}") from error


def ffmpeg(*args: str) -> None:
    run("ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-filter_threads", "1", *args)


def time_to_frame(seconds: Decimal) -> int:
    numerator, denominator = seconds.as_integer_ratio()
    return (2 * numerator * FPS + denominator) // (2 * denominator)


def read_edit_list(path: Path) -> EditList:
    return parse_edit_list(path.read_text(encoding="utf-8"), path.parent)


def parse_edit_list(contents: str, source_dir: Path) -> EditList:
    document = json.loads(contents, parse_float=Decimal, parse_int=Decimal)
    if not isinstance(document, dict) or not isinstance(document.get("clips"), list) or not document["clips"]:
        raise ValueError("edit list must contain a nonempty 'clips' array")
    profile = validate_profile(document.get("profile", DEFAULT_PROFILE_NAME))

    clips = []
    for index, entry in enumerate(document["clips"], start=1):
        if not isinstance(entry, dict) or not isinstance(entry.get("source"), str) or not entry["source"]:
            raise ValueError(f"clip {index} needs a nonempty source path")
        start, end = entry.get("start"), entry.get("end")
        if not all(isinstance(time, Decimal) and time.is_finite() for time in (start, end)):
            raise ValueError(f"clip {index} needs numeric start and end times in seconds")
        if start < 0 or end <= start or time_to_frame(end) <= time_to_frame(start):
            raise ValueError(f"clip {index} needs a nonnegative trim spanning at least one output frame")
        clips.append(Clip((source_dir / entry["source"]).resolve(), start, end))
    return EditList(clips, profile)


def source_signature(path: Path) -> tuple[int, int, int, int, int]:
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def source_hash(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def segment_key(
    clip: Clip, digest: str, ffmpeg_version: str, input_options: tuple[str, ...] = (),
    *, profile: PreviewProfile = DEFAULT_PROFILE,
) -> str:
    settings = {
        "version": 1,
        "ffmpeg": ffmpeg_version,
        "fps": FPS,
        "filter": profile.video_filter,
        "encode": ENCODE_OPTIONS,
        "mp4": MP4_OPTIONS,
    }
    if input_options:
        settings["input"] = input_options
    payload = {
        "source_sha256": digest,
        "start": clip.start.as_integer_ratio(),
        "end": clip.end.as_integer_ratio(),
        "settings": settings,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def segment_inputs(
    edit: EditList, cache: Path, source_options: dict[Path, tuple[str, ...]] | None,
    check_cancelled: Callable[[], None] | None = None,
) -> Iterator[tuple[Clip, Path, tuple[int, int, int, int, int], tuple[str, ...]]]:
    ffmpeg_version = run("ffmpeg", "-version").splitlines()[0]
    profile = PREVIEW_PROFILES[edit.profile]
    hashes = {}
    for clip in edit.clips:
        if check_cancelled is not None:
            check_cancelled()
        signature = source_signature(clip.source)
        if signature not in hashes:
            hashes[signature] = source_hash(clip.source)
        if source_signature(clip.source) != signature:
            raise ValueError(f"source changed during hashing: {clip.source}")
        input_options = source_options.get(clip.source, ()) if source_options else ()
        key = segment_key(clip, hashes[signature], ffmpeg_version, input_options, profile=profile)
        segment = cache / f"{key}.mp4"
        yield clip, segment, signature, input_options


def plan_render(edit: EditList, cache: Path, *, source_options: dict[Path, tuple[str, ...]] | None = None) -> dict:
    estimates = {"reused": 0, "encoded": 0, "reused_frames": 0, "encoded_frames": 0}
    segments = []
    outcomes = {}
    for clip, segment, _, _ in segment_inputs(edit, cache.resolve(), source_options):
        if segment not in outcomes:
            status = "cached" if segment.is_file() else "encode"
            outcomes[segment] = "reuse_in_render" if status == "encode" else status
        else:
            status = outcomes[segment]
        count = "encoded" if status == "encode" else "reused"
        frames = clip.frame_count
        estimates[count] += 1
        estimates[f"{count}_frames"] += frames
        segments.append({"status": status, "frames": frames})
    return {**estimates, "segments": segments}


@contextmanager
def temporary_path(directory: Path, suffix: str):
    with NamedTemporaryFile(dir=directory, prefix=".cutqueue-", suffix=suffix, delete=False) as handle:
        path = Path(handle.name)
    try:
        yield path
    finally:
        path.unlink(missing_ok=True)


def encode_segment(
    clip: Clip, target: Path, signature: tuple[int, int, int, int, int], input_options: tuple[str, ...] = (),
    *, profile: PreviewProfile = DEFAULT_PROFILE,
) -> None:
    first, stop = time_to_frame(clip.start), time_to_frame(clip.end)
    frame_count = stop - first
    filters = (
        f"setpts=PTS-STARTPTS,fps={FPS},trim=start_frame={first}:end_frame={stop},"
        f"setpts=PTS-STARTPTS,{profile.video_filter}"
    )
    with temporary_path(target.parent, ".mp4") as temp:
        ffmpeg(
            "-y", *input_options, "-i", str(clip.source), *VIDEO_ONLY, "-vf", filters,
            "-frames:v", str(frame_count), *ENCODE_OPTIONS, *MP4_OPTIONS, str(temp),
        )
        probe = json.loads(run(
            "ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
            "stream=nb_frames,time_base,duration_ts,width,height", "-of", "json", str(temp),
        ))
        streams = probe.get("streams", [])
        if not streams or streams[0].get("nb_frames") != str(frame_count):
            raise ValueError(f"{clip.source}: trim extends beyond available video frames")
        # The concat demuxer uses the MP4 duration to place the next segment.
        stream = streams[0]
        if (stream.get("width"), stream.get("height")) != (profile.width, profile.height):
            raise ValueError(f"{clip.source}: normalized segment has unexpected dimensions")
        expected_ticks = frame_count * FRAME_TICKS
        if stream.get("time_base") != f"1/{TIMESCALE}" or stream.get("duration_ts") != expected_ticks:
            raise ValueError(f"{clip.source}: normalized segment has inconsistent timing")
        if source_signature(clip.source) != signature:
            raise ValueError(f"source changed during encode: {clip.source}")
        temp.replace(target)


def assemble(segments: list[Path], cache: Path, output: Path) -> None:
    with temporary_path(cache, ".ffconcat") as manifest, temporary_path(output.parent, ".mp4") as temp:
        manifest.write_text(
            "ffconcat version 1.0\n" + "".join(f"file {segment.name}\n" for segment in segments),
            encoding="ascii",
        )
        # Concat offsets use microseconds and can drift across many short clips.
        # With B-frames disabled, packets are already in presentation order.
        timestamps = f"setts=ts=N*{FRAME_TICKS}:duration={FRAME_TICKS}:time_base=1/{TIMESCALE}"
        ffmpeg(
            "-y", "-f", "concat", "-safe", "1", "-i", str(manifest),
            *VIDEO_ONLY, "-c:v", "copy", "-bsf:v", timestamps, *MP4_OPTIONS, str(temp),
        )
        temp.replace(output)


def render(
    edit_list: Path, output: Path, cache: Path, *, source_options: dict[Path, tuple[str, ...]] | None = None,
) -> dict[str, int]:
    counts, _ = render_with_diagnostics(edit_list, output, cache, source_options=source_options)
    return counts


def render_with_diagnostics(
    edit_list: Path, output: Path, cache: Path, *, source_options: dict[Path, tuple[str, ...]] | None = None,
    check_cancelled: Callable[[], None] | None = None,
    record_segment_use: Callable[[Path], None] | None = None,
) -> tuple[dict[str, int], dict[str, int | float]]:
    started = perf_counter_ns()
    edit = read_edit_list(edit_list)
    profile = PREVIEW_PROFILES[edit.profile]
    cache, output = cache.resolve(), output.resolve()
    if output.suffix.lower() != ".mp4":
        raise ValueError("preview output must have an .mp4 extension")
    if output.is_relative_to(cache) or output == edit_list.resolve() or any(output == clip.source for clip in edit.clips):
        raise ValueError("preview must be outside the cache and distinct from the edit list and source clips")
    cache.mkdir(parents=True, exist_ok=True)
    output.parent.mkdir(parents=True, exist_ok=True)
    segments = []
    counts = {"reused": 0, "encoded": 0}
    reused_frames = encoded_frames = normalize_ns = 0
    for clip, segment, signature, input_options in segment_inputs(edit, cache, source_options, check_cancelled):
        frames = clip.frame_count
        if segment.is_file():
            counts["reused"] += 1
            reused_frames += frames
        else:
            normalize_started = perf_counter_ns()
            encode_segment(clip, segment, signature, input_options, profile=profile)
            normalize_ns += perf_counter_ns() - normalize_started
            counts["encoded"] += 1
            encoded_frames += frames
        segments.append(segment)
        if record_segment_use is not None:
            record_segment_use(segment)

    if check_cancelled is not None:
        check_cancelled()
    assemble_started = perf_counter_ns()
    assemble(segments, cache, output)
    finished = perf_counter_ns()
    return counts, {
        "reused_frames": reused_frames,
        "encoded_frames": encoded_frames,
        "normalize_ms": normalize_ns / 1_000_000,
        "assemble_ms": (finished - assemble_started) / 1_000_000,
        "total_ms": (finished - started) / 1_000_000,
    }


def generate_demo(directory: Path) -> None:
    directory = directory.resolve()
    directory.mkdir(parents=True, exist_ok=True)
    timelines = {"abc": "ABC", "cab": "CAB", "cab-trimmed": "CAB"}
    demo_files = [f"{label}.mp4" for label in DEMO_COLORS] + [f"{name}.json" for name in timelines]
    for name in demo_files:
        if (directory / name).exists():
            raise ValueError(f"demo file already exists: {directory / name}")

    for label, color in DEMO_COLORS.items():
        ffmpeg(
            "-n", "-f", "lavfi", "-i",
            f"color=c={color}:s={DEFAULT_PROFILE.width}x{DEFAULT_PROFILE.height}:r={FPS}:d={DEMO_DURATION}",
            *VIDEO_ONLY, "-vf", f"drawtext=font=Sans:text={label}:fontcolor=white:"
            "fontsize=96:x=(w-tw)/2:y=(h-th)/2",
            *ENCODE_OPTIONS, *MP4_OPTIONS, str(directory / f"{label}.mp4"),
        )
    for name, order in timelines.items():
        clips = [
            {
                "source": f"{label}.mp4",
                "start": 0.5,
                "end": 1.5 if name == "cab-trimmed" and label == "B" else 2,
            }
            for label in order
        ]
        (directory / f"{name}.json").write_text(json.dumps({"clips": clips}, indent=2) + "\n", encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    demo_parser = commands.add_parser("generate-demo", help="create three labeled clips and edit lists")
    demo_parser.add_argument("directory", type=Path)
    render_parser = commands.add_parser("render", help="render a JSON edit list to an MP4")
    render_parser.add_argument("edit_list", type=Path)
    render_parser.add_argument("output", type=Path)
    render_parser.add_argument("--cache-dir", type=Path, default=Path(".cutqueue-cache"))
    render_parser.add_argument("--diagnostics", action="store_true", help="include frame counts and phase timings")
    plan_parser = commands.add_parser("plan", help="estimate segment and frame reuse before rendering")
    plan_parser.add_argument("edit_list", type=Path)
    plan_parser.add_argument("--cache-dir", type=Path, default=Path(".cutqueue-cache"))
    args = parser.parse_args()

    try:
        if args.command == "generate-demo":
            generate_demo(args.directory)
        elif args.command == "plan":
            print(json.dumps(plan_render(read_edit_list(args.edit_list), args.cache_dir)))
        elif args.diagnostics:
            counts, diagnostics = render_with_diagnostics(args.edit_list, args.output, args.cache_dir)
            print(json.dumps({**counts, "diagnostics": diagnostics}))
        else:
            print(json.dumps(render(args.edit_list, args.output, args.cache_dir)))
    except (OSError, ValueError, RuntimeError) as error:
        parser.exit(1, f"cutqueue: {error}\n")


if __name__ == "__main__":
    main()
