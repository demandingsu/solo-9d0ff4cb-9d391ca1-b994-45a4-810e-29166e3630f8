"""对拍随机性质测试：任何可行解都满足网格、保序、挪动上限与端点一致约束。"""
import random

from app.alignment import align_beats, build_beat_points


def test_random_alignments_satisfy_all_constraints():
    rng = random.Random(20261205)
    checked = 0
    for _ in range(500):
        n = rng.randint(1, 12)
        note_beats = []
        cursor = 0.0
        for note_id in range(1, n + 1):
            start = round(cursor + rng.choice([0.0, 0.05, 0.1, 0.3, 0.5]), 3)
            end = round(start + rng.choice([0.25, 0.5, 0.75, 1.0, 1.5]), 3)
            note_beats.append((note_id, start, end))
            cursor = start + rng.choice([0.0, 0.25, 0.5])
        subdiv = rng.choice([2, 4, 8])
        max_move = rng.choice([0, 0.25, 0.5, 1, 2, 4])
        points = build_beat_points(note_beats)
        result = align_beats(points, subdiv, max_move)
        if not result.feasible:
            continue
        checked += 1

        slots = [result.slot_by_point[p.index] for p in points]
        # 格点编号非负且严格升序：异拍点不挤一格。
        assert all(g >= 0 for g in slots)
        assert all(slots[i] < slots[i + 1] for i in range(len(slots) - 1))

        total = 0.0
        for point, g in zip(points, slots):
            new_beat = g / subdiv
            assert abs(new_beat - point.beat) <= max_move + 1e-12
            # 新拍位必须真的是网格点。
            assert abs(new_beat * subdiv - round(new_beat * subdiv)) < 1e-12
            total += point.weight * abs(new_beat - point.beat)
        assert result.total_move == round(total, 9)

        # 同拍端点共格：原拍位相同的任意两个端点，对齐后的新拍位也必须相同。
        original_to_new: dict[float, float] = {}
        for point in points:
            new_beat = result.slot_by_point[point.index] / subdiv
            if point.beat in original_to_new:
                assert original_to_new[point.beat] == new_beat
            else:
                original_to_new[point.beat] = new_beat

    assert checked > 300  # 大部分随机例应当可解，避免测试空转


def test_random_locked_solutions_keep_locked_points_in_place():
    rng = random.Random(99)
    for _ in range(300):
        note_beats = []
        for note_id in range(1, rng.randint(1, 8) + 1):
            start = rng.choice([0, 0.5, 1, 1.5, 2])
            end = start + rng.choice([0.5, 1, 1.5])
            note_beats.append((note_id, float(start), float(end)))
        subdiv = rng.choice([2, 4, 8])
        points = build_beat_points(note_beats)
        # 只锁本来就在格点上的拍点，保证锁拍合法。
        locked = {
            p.index
            for p in points
            if abs(p.beat * subdiv - round(p.beat * subdiv)) < 1e-9
        }
        result = align_beats(points, subdiv, max_move=2, locked_indices=locked)
        if not result.feasible:
            continue
        for idx in locked:
            point = next(p for p in points if p.index == idx)
            assert result.slot_by_point[idx] / subdiv == point.beat
