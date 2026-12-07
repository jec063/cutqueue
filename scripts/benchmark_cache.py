"""Compare end-to-end preview renders with fresh and shared segment caches."""

import argparse
import json
from pathlib import Path
from statistics import median
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import perf_counter


ROOT = Path(__file__).resolve().parents[1]
EDITS = (
    ("abc", "A → B → C"),
    ("cab", "C → A → B"),
    ("cab-trimmed", "C → A → B with a shorter B"),
)
MODES = ("fresh", "shared")


def cutqueue(*args):
    return subprocess.run(
        [sys.executable, "-m", "cutqueue", *args], cwd=ROOT, check=True, stdout=subprocess.PIPE, text=True,
    ).stdout


def run_sequence(source_dir, trial_dir, mode):
    timings = []
    encoded_frames = []
    for edit, _ in EDITS:
        cache = trial_dir / (edit if mode == "fresh" else "cache")
        output = trial_dir / f"{edit}.mp4"
        started = perf_counter()
        report = cutqueue("render", source_dir / f"{edit}.json", output, "--cache-dir", cache, "--diagnostics")
        timings.append((perf_counter() - started) * 1000)
        encoded_frames.append(json.loads(report)["diagnostics"]["encoded_frames"])
    return timings, encoded_frames


def benchmark(runs):
    results = {mode: [] for mode in MODES}
    with TemporaryDirectory(prefix="cutqueue-benchmark-") as root:
        workspace = Path(root)
        sources = workspace / "sources"
        cutqueue("generate-demo", sources)
        for trial in range(runs):
            # Alternate which cache policy runs first to reduce ordering effects.
            for mode in MODES if trial % 2 == 0 else reversed(MODES):
                results[mode].append(run_sequence(sources, workspace / str(trial) / mode, mode))

    timings = {}
    frames = {}
    for mode, trials in results.items():
        frames[mode] = trials[0][1]
        if any(counts != frames[mode] for _, counts in trials):
            raise RuntimeError(f"Encoded frame counts changed between {mode} trials")
        timings[mode] = [median(column) for column in zip(*(times for times, _ in trials))]
        timings[mode].append(median(sum(times) for times, _ in trials))
        frames[mode] = [*frames[mode], sum(frames[mode])]
    return timings, frames


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=5, help="paired trials to measure (default: 5)")
    args = parser.parse_args()
    if args.runs < 1:
        parser.error("--runs must be positive")
    timings, frames = benchmark(args.runs)
    print(f"Median wall-clock time across {args.runs} paired trials.\n")
    print("| Edit | Fresh cache | Frames encoded | Shared cache | Frames encoded |")
    print("| --- | ---: | ---: | ---: | ---: |")
    for index, label in enumerate([label for _, label in EDITS] + ["Full sequence"]):
        print(f"| {label} | {timings['fresh'][index]:.0f} ms | {frames['fresh'][index]} "
              f"| {timings['shared'][index]:.0f} ms | {frames['shared'][index]} |")
    ratio = timings["shared"][-1] / timings["fresh"][-1]
    print(f"\nThe shared-cache sequence took {ratio:.1%} of the fresh-cache time.")


if __name__ == "__main__":
    main()
