# CutQueue

CutQueue renders a local video preview from a JSON edit list. It caches normalized segments so a timeline reorder can reuse every segment, and a trim change only encodes the affected segment. Previews are assembled with FFmpeg's concat demuxer and video stream copy.

## Setup

Use Python 3.11 or newer, `ffmpeg` with the `libx264` encoder, and `ffprobe` on `PATH`. The synthetic demo also needs FFmpeg's `drawtext` filter and a fontconfig `Sans` font. There are no Python package dependencies. On Debian or Ubuntu, the prerequisites are available as `python3`, `ffmpeg`, and `fonts-dejavu-core`.

## Edit-list format

Each entry names a local video file and gives the start and exclusive end in seconds. Paths are relative to the edit list's directory unless absolute. The order of the array is the playback order.

```json
{
  "clips": [
    { "source": "A.mp4", "start": 0.5, "end": 2 },
    { "source": "B.mp4", "start": 1, "end": 2.5 }
  ]
}
```

The renderer samples the first video stream at 30 fps. Trim boundaries are rounded to the nearest output frame, with ties rounded up. The rounded range must contain at least one frame and fit within the sampled source. Output is a silent 320×180 H.264 MP4 in `yuv420p`, with padding for other aspect ratios.

The cache defaults to `.cutqueue-cache` in the current directory. A segment key uses the source bytes' SHA-256, both trim boundaries, and the encoding settings. Moving a file or reordering the edit list preserves its segment keys. Each finished segment is moved into the cache atomically after its frame count is checked.

## Reproduce the demo

From the repository root, run the following in a shell. `mktemp` gives each demo a fresh directory and an empty cache.

```sh
demo_dir=$(mktemp -d)
python3 -m cutqueue generate-demo "$demo_dir"

python3 -m cutqueue render "$demo_dir/abc.json" \
  "$demo_dir/abc-preview.mp4" --cache-dir "$demo_dir/cache"
python3 -m cutqueue render "$demo_dir/cab.json" \
  "$demo_dir/cab-preview.mp4" --cache-dir "$demo_dir/cache"
python3 -m cutqueue render "$demo_dir/cab-trimmed.json" \
  "$demo_dir/cab-trimmed-preview.mp4" --cache-dir "$demo_dir/cache"

printf 'Open the previews in %s\n' "$demo_dir"
```

| Preview | Playback order | Duration | Reused | Newly encoded |
| --- | --- | ---: | ---: | ---: |
| `abc-preview.mp4` | Red A → Green B → Blue C | 4.5 s | 0 | 3 |
| `cab-preview.mp4` | Blue C → Red A → Green B | 4.5 s | 3 | 0 |
| `cab-trimmed-preview.mp4` | Blue C → Red A → Green B | 4.0 s | 2 | 1 |

The third edit changes B's end from 2.0 to 1.5 seconds while keeping the other trims and the order from the second edit.

## Tests

```sh
python3 -m unittest discover -s tests -v
```

The integration tests decode the rendered frames to check the clip sequence, verify video properties and duration with ffprobe, and assert cache counts for all three demo edits. They also verify that cache identity follows file content and that a short encode leaves no cache entry.
