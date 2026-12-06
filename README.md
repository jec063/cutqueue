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

### Measure render work

Add `--diagnostics` to each `render` command above to report output frames reused and encoded, plus wall-clock milliseconds spent normalizing new segments, assembling the MP4, and running the full renderer. Normalization includes encoding and validating new segments. The total also includes edit-list loading, source hashing, and cache lookups.

| Timeline | Frames reused | Frames encoded |
| --- | ---: | ---: |
| A → B → C | 0 | 135 |
| C → A → B | 135 | 0 |
| C → A → B with a shorter B | 90 | 30 |

Frame counts use the 30 fps preview grid and count each appearance of a segment in the timeline. Run timings vary with media, hardware, and system load.

## Local timeline editor

From the repository root, start the editor with `python3 -m cutqueue_web` and open `http://127.0.0.1:3000` in a browser that plays H.264 MP4. Use `--port` to choose a different local port. The editor uses the same Python and FFmpeg setup as the CLI.

Start with an empty project to reproduce the cache counts below.

```sh
python3 -m cutqueue_web --project-dir "$(mktemp -d)"
```

1. Click **Queue preview** on the initial A → B → C timeline. Once the job finishes, play the video and check for **0 reused** and **3 encoded**.
2. Move C left twice and queue another preview. The video opens with C and reports **3 reused** and **0 encoded**.
3. Change B's **End (s)** to `1.5` and queue another preview. The video is 4 seconds long and reports **2 reused** and **1 encoded**.
4. Open **Revision 1** in **Cut history** to restore A → B → C and view its saved MP4 immediately. The cache counts describe the original render.

The editor queues a snapshot of the current timeline and lets you continue editing while the worker renders. **Render queue** shows which jobs are queued, rendering, saved, or failed. The local worker renders one job at a time in submission order so later jobs can reuse segments from earlier jobs. Queued and interrupted jobs resume when you restart with the same project directory. Each project supports one running worker.

The worker saves each completed preview, edit list, and render diagnostics together in SQLite. The preview panel shows frame reuse and timing from the original render of each saved revision. Revisions saved before diagnostics were introduced show segment counts. The editor opens the newest saved revision on reload. You can reopen an older cut and queue changes as a new revision. **Reset timeline** restores the initial edit.

### Use your own footage

Click **Import clip** and select an MP4 or MOV video up to 256 MiB. CutQueue copies the file into the project and shows a thumbnail and its usable video duration in seconds. Click **+** beside the clip to add it to the timeline. You can trim and reorder it alongside the demo clips. The preview uses the first video track and is silent.

The project directory defaults to `.cutqueue-project` and contains the demo footage, imported originals, segment cache, and SQLite files. Imported clips and saved revisions are available when you restart with the same project directory. Importing an identical file again reuses the existing source, even under a different filename. The renderer CLI continues to support edit lists that reference media files directly.

### Queue API

`POST /api/jobs` accepts the edit-list format and returns `202 Accepted` with the job ID. Use the source IDs from `GET /api/demo` when referencing imported footage. `GET /api/jobs` lists jobs, and `GET /api/jobs/<id>` reports a job's status, revision ID and cache counts on success, or an error on failure. Fetch a completed preview at `GET /api/revisions/<id>/preview.mp4` using its revision ID. The original `POST /api/render` endpoint submits to the same queue, waits, and returns the MP4.

## Tests

```sh
python3 -m unittest discover -s tests -v
```

The renderer integration tests decode the rendered frames to check clip sequence, verify timing and format with ffprobe, and assert cache counts. The editor integration tests also check queue recovery, invalid uploads, import deduplication, and cache reuse with imported clips after a restart.
