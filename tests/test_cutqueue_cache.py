from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from cutqueue_cache import SegmentCache


class SegmentCacheTest(unittest.TestCase):
    def test_budget_respects_persisted_recency_and_preserves_unrelated_files(self):
        with TemporaryDirectory(prefix="cutqueue-cache-budget-") as temporary:
            project = Path(temporary)
            cache = project / "cache"
            cache.mkdir()
            database = project / "project.sqlite3"
            a, b, c, oversized = (cache / f"{digit * 64}.mp4" for digit in "abcd")
            for file in (a, b, c):
                file.write_bytes(b"x" * 30)
            import_file = project / "original.mp4"
            import_file.write_bytes(b"media")
            link = cache / f"{'e' * 64}.mp4"
            link.symlink_to(import_file)
            partial = cache / ".cutqueue-test.mp4"
            partial.write_bytes(b"not yet a segment")
            unrelated = cache / "notes.mp4"
            unrelated.write_bytes(b"unrelated")

            initial = SegmentCache(cache, database)
            initial.maintain([a, b, c])
            initial.maintain([a])
            original_mtime = a.stat().st_mtime_ns

            limited = SegmentCache(cache, database, budget_bytes=60)
            limited.maintain([])
            self.assertEqual(limited.stats(), {"segments": 2, "bytes": 60, "budget_bytes": 60})
            self.assertEqual({path for path, _ in limited.entries()}, {a, c})
            self.assertEqual(a.stat().st_mtime_ns, original_mtime)

            oversized.write_bytes(b"x" * 100)
            limited.maintain([oversized])
            self.assertEqual({path for path, _ in limited.entries()}, {a, c})
            self.assertFalse(oversized.exists())
            self.assertEqual(import_file.read_bytes(), b"media")
            self.assertTrue(link.is_symlink())
            self.assertTrue(partial.is_file())
            self.assertTrue(unrelated.is_file())


if __name__ == "__main__":
    unittest.main()
