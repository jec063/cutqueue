import unittest

from cutqueue_compare import compare_edits


def clip(source, start=0, end=1):
    return {"source": source, "start": start, "end": end}


class CompareEditsTest(unittest.TestCase):
    def test_pure_reorder_marks_the_minimum_exact_placements_as_moved(self):
        a, b, c = (clip(source) for source in "ABC")
        diff = compare_edits({"clips": [a, b, c]}, {"clips": [c, a, b]})
        self.assertEqual(diff["counts"], {"unchanged": 2, "moved": 1, "retrimmed": 0, "added": 0, "removed": 0})
        self.assertEqual(diff["matching_frames"], 90)
        self.assertEqual(diff["rows"][0], {
            "kind": "moved", "before": {**c, "position": 3}, "after": {**c, "position": 1},
        })

    def test_identical_duplicates_are_paired_once_before_other_trims(self):
        a, other_trim, changed = clip("A"), clip("A", 1, 2), clip("A", 1, 1.5)
        diff = compare_edits({"clips": [a, a, other_trim, clip("C")]}, {"clips": [a, changed, a, clip("D")]})
        self.assertEqual(diff["counts"], {"unchanged": 2, "moved": 0, "retrimmed": 1, "added": 1, "removed": 1})
        self.assertEqual(diff["matching_frames"], 60)
        before_positions = [row["before"]["position"] if row["before"] else None for row in diff["rows"]]
        self.assertEqual(before_positions, [1, 3, 2, None, 4])
        self.assertEqual([row["kind"] for row in diff["rows"]], ["unchanged", "retrimmed", "unchanged", "added", "removed"])

    def test_insertions_and_removals_do_not_count_shifted_rows_as_moves(self):
        a, b, c, d = (clip(source) for source in "ABCD")
        diff = compare_edits({"clips": [a, b, c]}, {"clips": [d, a, b]})
        self.assertEqual(diff["counts"], {"unchanged": 2, "moved": 0, "retrimmed": 0, "added": 1, "removed": 1})

    def test_a_profile_change_keeps_clip_matches_but_invalidates_all_matching_frames(self):
        timeline = {"clips": [clip("A", .5, 1)]}
        diff = compare_edits(timeline, {**timeline, "profile": "review"})
        self.assertEqual((diff["before_profile"], diff["after_profile"]), ("quick", "review"))
        self.assertEqual((diff["counts"]["unchanged"], diff["matching_frames"]), (1, 0))


if __name__ == "__main__":
    unittest.main()
