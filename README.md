# CutQueue

CutQueue is a local video editor that reuses unchanged segments when you reorder clips or adjust trims.

![36-second demo of moving clip C to the start of the cut, playing the reordered preview, and showing 3 reused and 0 encoded](docs/demo.gif)

[View or download the 36-second MP4](docs/demo.mp4)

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

The renderer samples the first video stream at 30 fps. Trim boundaries are rounded to the nearest output frame, with ties rounded up. The rounded range must contain at least one frame and fit within the sampled source. Output is a silent H.264 MP4 in `yuv420p`, with padding for other aspect ratios.

An edit list can include a top-level `"profile"` field. **Quick** (`"quick"`, 320×180) is the default when the field is omitted. **Review** (`"review"`, 640×360) is useful for a larger playback copy. Cache reuse is calculated for the selected profile, including in `cutqueue plan`.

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

### Check the cache before rendering

Choose **Check cache** in the editor to see which timeline placements can reuse cached frames and which will need encoding. The check uses the current segment cache. If a segment is missing and appears more than once, the first placement needs an encode and later placements can reuse it in the same render.

The CLI reports the same estimate in JSON. After the first demo render, this command predicts zero newly encoded frames for the reorder.

```sh
python3 -m cutqueue plan "$demo_dir/cab.json" --cache-dir "$demo_dir/cache"
```

Checking the cache leaves the queue, revisions, and cache files untouched. Results describe the cache at check time, so another render can change the estimate before you queue yours.

### Limit the editor cache

The timeline shows the number of cached segments and their disk usage. To set a retention budget, start the editor with `--cache-budget-mib`.

```sh
python3 -m cutqueue_web --cache-budget-mib 64
```

The worker applies the budget at startup and between jobs, so an active render can use all its segments through assembly. It discards segments too large to fit on their own, then evicts the least recently used segments until the cache fits. Recency survives restart. Imported media and saved previews are stored separately and remain available after eviction.

The editor defaults to unlimited retention. A budget of `0` evicts the segment files after each render. Pass the budget again when restarting the editor. Use a separate segment cache when running the standalone CLI alongside the editor.

### Measure render work

Add `--diagnostics` to each `render` command above to report output frames reused and encoded, plus wall-clock milliseconds spent normalizing new segments, assembling the MP4, and running the full renderer. Normalization includes encoding and validating new segments. The total also includes edit-list loading, source hashing, and cache lookups.

| Timeline | Frames reused | Frames encoded |
| --- | ---: | ---: |
| A → B → C | 0 | 135 |
| C → A → B | 135 | 0 |
| C → A → B with a shorter B | 90 | 30 |

Frame counts use the 30 fps preview grid and count each appearance of a segment in the timeline. Run timings vary with media, hardware, and system load.

### Cache benchmark

The shared cache reduced the median end-to-end time for this three-edit sequence from **2.00 s to 1.19 s**, a **40.4% reduction**. It reduced encoding from **390 to 165 frames**. The reorder alone went from **676 ms to 178 ms** and encoded zero frames.

| Edit | Fresh cache time | Frames encoded | Shared cache time | Frames encoded |
| --- | ---: | ---: | ---: | ---: |
| A → B → C | 654 ms | 135 | 667 ms | 135 |
| C → A → B | 676 ms | 135 | 178 ms | 0 |
| C → A → B with a shorter B | 651 ms | 120 | 330 ms | 30 |
| Full sequence | 2,004 ms | 390 | 1,194 ms | 165 |

```sh
python3 scripts/benchmark_cache.py --runs 7
```

The benchmark uses the same synthetic inputs and edit lists for both cache policies. The fresh-cache policy starts each preview with an empty segment cache. The shared-cache policy starts empty and carries the cache across all three revisions. It alternates policy order across trials and times from CLI launch through MP4 output and process exit. Source generation happens before timing. The full-sequence row is the median of the sequence totals.

These measurements come from seven paired trials on a Linux cloud instance with a four-vCPU quota, Python 3.12.14, and FFmpeg 7.1.5.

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

The editor queues a snapshot of the current timeline and lets you continue editing while the worker renders. The local worker renders one job at a time in submission order so later jobs can reuse segments from earlier jobs. Queued and interrupted jobs resume when you restart with the same project directory. Each project supports one running worker.

Use **Cancel** in the render queue to cancel a queued job immediately or stop a running job after its current FFmpeg step. Cancellation saves no revision. Any completed segments stay in the cache. Use **Retry** on a canceled or failed job to queue its original edit as a new attempt, with a link to the earlier job. A cancellation request also survives restart.

The worker saves each completed preview, edit list, and render diagnostics together in SQLite. The preview panel shows frame reuse and timing from the original render of each saved revision. Revisions saved before diagnostics were introduced show segment counts. The editor opens the newest saved revision on reload. You can reopen an older cut and queue changes as a new revision. **Reset timeline** restores the initial edit.

Use **Preview quality** in the timeline to switch between Quick and Review. Each saved revision restores its selected profile. **Download MP4** saves the preview currently shown in the player.

Open **Compare revisions** in **Cut history** to inspect moves, trim changes, additions, and removals between two saved cuts. The comparison keeps the longest in-order set of exact source and trim matches, then pairs the remaining exact copies as moves. It pairs remaining trims of the same source in occurrence order, so repeated clips are counted once per placement. The matching frame count requires identical source, trim, and profile. Use **Check cache** to see whether those segments are currently retained.

### Use your own footage

Click **Import clip** and select an MP4 or MOV video up to 256 MiB. CutQueue copies the file into the project and shows a thumbnail and its usable video duration in seconds. Click **+** beside the clip to add it to the timeline. You can trim and reorder it alongside the demo clips. The preview uses the first video track and is silent.

The project directory defaults to `.cutqueue-project` and contains the demo footage, imported originals, segment cache, and SQLite files. Imported clips and saved revisions are available when you restart with the same project directory. Importing an identical file again reuses the existing source, even under a different filename. The renderer CLI continues to support edit lists that reference media files directly.

### Queue API

`POST /api/jobs` accepts the edit-list format and returns `202 Accepted` with the job ID. Use the source IDs from `GET /api/demo` when referencing imported footage. `GET /api/jobs` lists jobs, and `GET /api/jobs/<id>` reports a job's status, revision ID and cache counts on success, or an error on failure. Fetch a completed preview at `GET /api/revisions/<id>/preview.mp4` using its revision ID. The original `POST /api/render` endpoint submits to the same queue, waits, and returns the MP4.

`POST /api/jobs/<id>/cancel` cancels a queued job immediately and puts a running job in `cancelling` until its worker stops. `POST /api/jobs/<id>/retry` returns the new attempt with a `retry_of` field. Repeating the request returns the same attempt. Send both requests with `Content-Type: application/json`.

`POST /api/render-plan` accepts the same edit list as `POST /api/jobs`. It returns estimated `reused`, `encoded`, `reused_frames`, and `encoded_frames` totals, plus a `segments` array in timeline order. Each segment reports its frame count and `cached`, `encode`, or `reuse_in_render` status.

`GET /api/cache` returns the number of retained `segments`, their total `bytes`, and the configured `budget_bytes` (`null` for unlimited retention).

`GET /api/revision-diff?from=1&to=2` compares two saved revisions. It returns their profiles, counts by change type, `matching_frames`, and rows with the old and new one-based timeline positions and trims.

## Tests

[![GitHub Actions integration tests](https://github.com/jec063/cutqueue/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/jec063/cutqueue/actions/workflows/tests.yml)

```sh
python3 -m unittest discover -s tests -v
```

The renderer integration tests decode the rendered frames to check clip sequence, verify timing and format with ffprobe, and assert cache counts. The editor integration tests also check cancellation during rendering and publication, retry deduplication, queue recovery, and media import.
