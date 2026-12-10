"""Compare two saved timelines without consulting the live cache."""

from collections import defaultdict, deque
from decimal import Decimal

from cutqueue import DEFAULT_PROFILE_NAME, time_to_frame


def ordered_matches(before, after):
    """Find a longest common subsequence of exact placements."""
    lengths = [[0] * (len(after) + 1) for _ in range(len(before) + 1)]
    for i in range(len(before) - 1, -1, -1):
        for j in range(len(after) - 1, -1, -1):
            if before[i] == after[j]:
                lengths[i][j] = 1 + lengths[i + 1][j + 1]
            else:
                lengths[i][j] = max(lengths[i + 1][j], lengths[i][j + 1])

    i = j = 0
    while i < len(before) and j < len(after):
        if before[i] == after[j]:
            yield i, j
            i += 1
            j += 1
        elif lengths[i + 1][j] > lengths[i][j + 1]:
            i += 1
        else:
            j += 1


def match_remaining(before, after, used_before, matches, kind):
    available = defaultdict(deque)
    for index, key in enumerate(before):
        if index not in used_before:
            available[key].append(index)
    for index, key in enumerate(after):
        if index not in matches and available.get(key):
            earlier = available[key].popleft()
            used_before.add(earlier)
            matches[index] = earlier, kind


def compare_edits(before, after):
    earlier = before["clips"]
    later = after["clips"]
    before_profile = before.get("profile", DEFAULT_PROFILE_NAME)
    after_profile = after.get("profile", DEFAULT_PROFILE_NAME)
    earlier_ranges = [(clip["source"], clip["start"], clip["end"]) for clip in earlier]
    later_ranges = [(clip["source"], clip["start"], clip["end"]) for clip in later]

    matches = {j: (i, "unchanged") for i, j in ordered_matches(earlier_ranges, later_ranges)}
    used_before = {i for i, _ in matches.values()}
    match_remaining(earlier_ranges, later_ranges, used_before, matches, "moved")
    match_remaining(
        [clip["source"] for clip in earlier], [clip["source"] for clip in later],
        used_before, matches, "retrimmed",
    )

    rows = []
    counts = {kind: 0 for kind in ("unchanged", "moved", "retrimmed", "added", "removed")}
    matching_frames = 0
    for index, clip in enumerate(later):
        previous, kind = matches.get(index, (None, "added"))
        rows.append({
            "kind": kind,
            "before": {**earlier[previous], "position": previous + 1} if previous is not None else None,
            "after": {**clip, "position": index + 1},
        })
        counts[kind] += 1
        if kind in {"unchanged", "moved"} and before_profile == after_profile:
            matching_frames += time_to_frame(Decimal(str(clip["end"]))) - time_to_frame(Decimal(str(clip["start"])))

    for index, clip in enumerate(earlier):
        if index not in used_before:
            rows.append({"kind": "removed", "before": {**clip, "position": index + 1}, "after": None})
            counts["removed"] += 1
    return {
        "before_profile": before_profile,
        "after_profile": after_profile,
        "counts": counts,
        "matching_frames": matching_frames,
        "rows": rows,
    }
