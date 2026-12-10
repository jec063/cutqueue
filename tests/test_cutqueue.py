from fractions import Fraction
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


ROOT = Path(__file__).resolve().parents[1]


def command(*args, check=True):
    return subprocess.run(args, cwd=ROOT, check=check, capture_output=True)


def cli(*args, check=True):
    result = command(sys.executable, "-m", "cutqueue", *args, check=False)
    if check and result.returncode:
        raise AssertionError(result.stderr.decode())
    return result


class RendererTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="cutqueue test ")
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.cache = self.directory / "cache"
        cli("generate-demo", self.directory)

    def assert_preview(self, path, expected_frames, *, size=(320, 180)):
        probe = json.loads(command(
            "ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", path,
        ).stdout)
        self.assertEqual(len(probe["streams"]), 1)
        stream = probe["streams"][0]
        self.assertEqual(stream["codec_type"], "video")
        self.assertEqual(stream["codec_name"], "h264")
        self.assertEqual((stream["width"], stream["height"]), size)
        self.assertEqual(stream["pix_fmt"], "yuv420p")
        self.assertEqual(Fraction(stream["avg_frame_rate"]), 30)
        self.assertEqual(Fraction(stream["start_time"]), 0)
        expected_duration = Fraction(len(expected_frames), 30)
        actual_duration = int(stream["duration_ts"]) * Fraction(stream["time_base"])
        self.assertLessEqual(abs(actual_duration - expected_duration), Fraction(1, 30))
        self.assertLessEqual(abs(Fraction(probe["format"]["duration"]) - expected_duration), Fraction(1, 30))

        pixels = command(
            "ffmpeg", "-v", "error", "-i", path, "-filter_threads", "1", "-vf",
            "crop=24:24:8:8,scale=1:1,format=rgb24", "-threads:v", "1", "-f", "rawvideo", "-",
        ).stdout
        self.assertEqual(len(pixels), 3 * len(expected_frames))
        labels = []
        for offset in range(0, len(pixels), 3):
            channels = pixels[offset:offset + 3]
            strongest, runner_up, _ = sorted(channels, reverse=True)
            self.assertGreater(strongest - runner_up, 30)
            labels.append("ABC"[channels.index(strongest)])
        self.assertEqual("".join(labels), expected_frames)

    def test_demo_renders_reordered_and_retrimmed_timeline(self):
        cases = (
            ("abc", {"reused": 0, "encoded": 3}, "A" * 45 + "B" * 45 + "C" * 45, 0),
            ("cab", {"reused": 3, "encoded": 0}, "C" * 45 + "A" * 45 + "B" * 45, 135),
            ("cab-trimmed", {"reused": 2, "encoded": 1}, "C" * 45 + "A" * 45 + "B" * 30, 90),
        )
        for name, counts, frames, reused_frames in cases:
            with self.subTest(edit=name):
                output = self.directory / f"{name}-preview.mp4"
                edit = self.directory / f"{name}.json"
                plan = json.loads(cli("plan", edit, "--cache-dir", self.cache).stdout)
                self.assertEqual((plan["reused"], plan["encoded"]), (counts["reused"], counts["encoded"]))
                self.assertEqual((plan["reused_frames"], plan["encoded_frames"]), (reused_frames, len(frames) - reused_frames))
                result = cli("render", edit, output, "--cache-dir", self.cache, "--diagnostics")
                reported = json.loads(result.stdout)
                diagnostics = reported.pop("diagnostics")
                self.assertEqual(reported, counts)
                self.assertEqual(diagnostics["reused_frames"], reused_frames)
                self.assertEqual(diagnostics["encoded_frames"], len(frames) - reused_frames)
                self.assertEqual(diagnostics["normalize_ms"] > 0, counts["encoded"] > 0)
                self.assertGreater(diagnostics["assemble_ms"], 0)
                self.assertGreaterEqual(diagnostics["total_ms"], diagnostics["normalize_ms"] + diagnostics["assemble_ms"])
                self.assert_preview(output, frames)
        self.assertEqual(len(list(self.cache.iterdir())), 4)

    def test_review_profile_uses_its_own_cache_and_keeps_default_preview_compatible(self):
        clips = json.loads((self.directory / "abc.json").read_text())["clips"][:2]
        quick = self.directory / "quick.json"
        quick.write_text(json.dumps({"clips": clips}))
        review = self.directory / "review.json"
        review.write_text(json.dumps({"profile": "review", "clips": clips}))
        preview = self.directory / "preview.mp4"
        first = cli("render", quick, preview, "--cache-dir", self.cache)
        self.assertEqual(json.loads(first.stdout), {"reused": 0, "encoded": 2})
        self.assert_preview(preview, "A" * 45 + "B" * 45)
        quick_segments = set(self.cache.iterdir())

        planned = json.loads(cli("plan", review, "--cache-dir", self.cache).stdout)
        self.assertEqual((planned["reused_frames"], planned["encoded_frames"]), (0, 90))
        self.assertEqual(set(self.cache.iterdir()), quick_segments)
        second = cli("render", review, preview, "--cache-dir", self.cache)
        self.assertEqual(json.loads(second.stdout), {"reused": 0, "encoded": 2})
        self.assert_preview(preview, "A" * 45 + "B" * 45, size=(640, 360))
        self.assertEqual(len(set(self.cache.iterdir()) - quick_segments), 2)

        review.write_text(json.dumps({"profile": "review", "clips": clips[::-1]}))
        third = cli("render", review, preview, "--cache-dir", self.cache)
        self.assertEqual(json.loads(third.stdout), {"reused": 2, "encoded": 0})
        self.assert_preview(preview, "B" * 45 + "A" * 45, size=(640, 360))
        explicit_quick = json.loads(quick.read_text()) | {"profile": "quick"}
        quick.write_text(json.dumps(explicit_quick))
        default_again = cli("render", quick, preview, "--cache-dir", self.cache)
        self.assertEqual(json.loads(default_again.stdout), {"reused": 2, "encoded": 0})
        self.assert_preview(preview, "A" * 45 + "B" * 45)

        review.write_text(json.dumps({"profile": "unknown", "clips": clips}))
        invalid = cli("plan", review, "--cache-dir", self.cache, check=False)
        self.assertEqual(invalid.returncode, 1)
        self.assertIn(b"Preview profile must be one of", invalid.stderr)

    def test_one_frame_segments_stay_on_the_output_frame_grid(self):
        order = "ABC" * 34
        edit = self.directory / "one-frame-cuts.json"
        edit.write_text(json.dumps({
            "clips": [{"source": f"{label}.mp4", "start": 0, "end": 0.04} for label in order],
        }))
        output = self.directory / "one-frame-cuts.mp4"
        plan = json.loads(cli("plan", edit, "--cache-dir", self.cache).stdout)
        self.assertEqual((plan["reused"], plan["encoded"], plan["reused_frames"], plan["encoded_frames"]), (99, 3, 99, 3))
        self.assertEqual(plan["segments"], [
            {"status": "encode" if index < 3 else "reuse_in_render", "frames": 1} for index in range(len(order))
        ])
        self.assertFalse(self.cache.exists())
        self.assertFalse(output.exists())
        result = cli("render", edit, output, "--cache-dir", self.cache)
        self.assertEqual(json.loads(result.stdout), {"reused": 99, "encoded": 3})
        self.assert_preview(output, order)
        packets = json.loads(command(
            "ffprobe", "-v", "error", "-show_packets", "-show_entries", "packet=pts,dts,duration",
            "-of", "json", output,
        ).stdout)["packets"]
        self.assertEqual(packets, [
            {"pts": index * 1000, "dts": index * 1000, "duration": 1000}
            for index in range(len(order))
        ])

    def test_cache_follows_contents_even_at_a_different_path(self):
        edit = self.directory / "edit.json"
        output = self.directory / "out.mp4"
        source = self.directory / "moved A.mp4"
        edit.write_text('{"clips":[{"source":"A.mp4","start":0,"end":1}]}')
        first = cli("render", edit, output, "--cache-dir", self.cache)
        self.assertEqual(json.loads(first.stdout), {"reused": 0, "encoded": 1})

        (self.directory / "A.mp4").rename(source)
        edit.write_text('{"clips":[{"source":"moved A.mp4","start":0.0,"end":1.00}]}')
        moved = cli("render", edit, output, "--cache-dir", self.cache)
        self.assertEqual(json.loads(moved.stdout), {"reused": 1, "encoded": 0})

        (self.directory / "C.mp4").replace(source)
        changed = cli("render", edit, output, "--cache-dir", self.cache)
        self.assertEqual(json.loads(changed.stdout), {"reused": 0, "encoded": 1})
        self.assert_preview(output, "C" * 30)

    def test_short_encode_leaves_no_cache_entry_or_preview(self):
        edit = self.directory / "out-of-range.json"
        edit.write_text('{"clips":[{"source":"A.mp4","start":0,"end":4}]}')
        output = self.directory / "out.mp4"
        for _ in range(2):
            result = cli("render", edit, output, "--cache-dir", self.cache, check=False)
            self.assertEqual(result.returncode, 1)
            self.assertIn(b"trim extends beyond available video frames", result.stderr)
            self.assertEqual(list(self.cache.iterdir()), [])
            self.assertFalse(output.exists())


if __name__ == "__main__":
    unittest.main()
