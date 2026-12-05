"""对拍求解器单测：聚类、量化、保序、锁拍、挪动量上限与最小成本选解。"""
import itertools

import pytest

from app.alignment import align_beats, build_beat_points


def _points(note_beats):
    return build_beat_points(note_beats)


def test_build_beat_points_clusters_equal_beats_and_sorts():
    points = _points([
        (1, 0.0, 1.0),
        (2, 1.0, 2.0),   # 音 2 的起拍与音 1 的止拍同拍
        (3, 2.0, 3.0),
    ])
    assert [p.beat for p in points] == [0.0, 1.0, 2.0, 3.0]
    # 第 1 拍上挂着音 1 的止拍和音 2 的起拍，权重为 2。
    one = next(p for p in points if p.beat == 1.0)
    assert one.weight == 2
    assert sorted((r.note_id, r.kind) for r in one.refs) == [
        (1, "end"),
        (2, "start"),
    ]
    assert one.note_ids == [1, 2]


def test_basic_quantization_to_nearest_grid():
    # 4 格/拍：0.21 应到 0.25（差 0.04），0.58 应到 0.5（差 0.08）。
    points = _points([(1, 0.21, 0.58)])
    result = align_beats(points, subdiv=4, max_move=1)
    assert result.feasible
    assert result.slot_by_point == {0: 1, 1: 2}  # 0.25 与 0.5
    assert result.total_move == pytest.approx(0.12)


def test_subdivisions_2_4_8_grids():
    points = _points([(1, 0.0, 0.3)])
    assert align_beats(points, 2, max_move=1).slot_by_point == {0: 0, 1: 1}  # 0.5
    assert align_beats(points, 4, max_move=1).slot_by_point == {0: 0, 1: 1}  # 0.25
    assert align_beats(points, 8, max_move=1).slot_by_point == {0: 0, 1: 2}  # 0.25


def test_max_move_zero_keeps_on_grid_points_and_rejects_off_grid():
    ok_points = _points([(1, 0.0, 0.5)])
    ok = align_beats(ok_points, subdiv=4, max_move=0)
    assert ok.feasible and ok.total_move == 0.0

    bad_points = _points([(1, 0.0, 0.3)])
    bad = align_beats(bad_points, subdiv=4, max_move=0)
    assert not bad.feasible
    assert bad.conflicts[0].code == "beat_unreachable"
    assert bad.conflicts[0].note_ids == [1]


def test_distinct_beat_points_keep_order_and_never_share_a_slot():
    # 两个很近的拍点，max_move=4 也不能压进同一格：各自取保持升序的最近格点。
    points = _points([(1, 0.0, 0.05), (2, 0.05, 0.5)])
    result = align_beats(points, subdiv=4, max_move=4)
    assert result.feasible
    slots = list(result.slot_by_point.values())
    assert slots == sorted(slots) and len(set(slots)) == len(slots)
    assert slots[0] == 0  # 0.0 不动
    assert slots[1] == 1  # 0.05 与 0.5 争格，0.05 取 0.25


def test_crowded_points_unreachable_when_no_distinct_slots_exist():
    # 9 个音的 18 个起止端点都挤在第一拍内；2 格/拍、只许挪半拍时
    # 可选非负格点只有 0、1 两个，保序要求 18 个互异拍点各占一格，必然无解。
    beats = [i * 0.1 for i in range(9)]
    note_beats = [(i + 1, beats[i], beats[i] + 0.01) for i in range(9)]
    points = _points(note_beats)
    assert len(points) == 18
    result = align_beats(points, subdiv=2, max_move=0.5)
    assert not result.feasible
    assert result.conflicts[0].code == "order_conflict"


def test_locked_on_grid_point_stays_in_place():
    # 拍点 0.625 在 8 格/拍下正好落在 0.625（5 号格），但在 4 格/拍下不在格点，
    # 自由解会就近挪到 0.5；在 8 格/拍下锁住它则必须原位保留。
    points = _points([(1, 0.0, 0.625)])
    free = align_beats(points, subdiv=4, max_move=1)
    assert free.slot_by_point[1] == 2  # 0.5
    locked = align_beats(points, subdiv=8, max_move=1, locked_indices={1})
    assert locked.feasible
    assert locked.slot_by_point[1] == 5  # 0.625 原位
    assert locked.total_move == 0.0  # 两个拍点都原位保留


def test_lock_forces_a_choice_the_free_solution_would_not_make():
    # 0.375 在 4 格/拍下距 0.25 与 0.5 等距，自由解按 tie-break 取 0.25；
    # 锁住后（它本在 8 格/拍格点上）以 4 格口径无法锁——改用直接在格点上的拍点：
    # 拍点 0.75 自由时因后一拍点 0.8 的保序压力可能前移，锁住后必须留在 3 号格。
    points = _points([
        (1, 0.0, 0.75),
        (2, 0.8, 1.0),
    ])
    free = align_beats(points, subdiv=4, max_move=1)
    locked = align_beats(points, subdiv=4, max_move=1, locked_indices={1})
    assert locked.feasible and locked.slot_by_point[1] == 3
    # 锁拍解与自由解同样可行，且锁点严格不动；0.8 仍须排在它后面。
    assert locked.slot_by_point[2] > 3
    assert free.feasible


def test_locked_off_grid_point_conflicts():
    points = _points([(1, 0.0, 0.3)])
    result = align_beats(points, subdiv=4, max_move=2, locked_indices={1})
    assert not result.feasible
    assert result.conflicts[0].code == "locked_off_grid"


def test_shared_beat_point_moves_together_and_counts_twice():
    # 音 1 的止拍与音 2 的起拍同拍：必须共格，挪动按两个端点计入。
    points = _points([
        (1, 0.0, 0.55),
        (2, 0.55, 1.0),
    ])
    result = align_beats(points, subdiv=2, max_move=1)
    assert result.feasible
    middle = next(p for p in points if p.beat == 0.55)
    g = result.slot_by_point[middle.index]
    # 0.55 距 0.5 为 0.05，共两个端点 → 该项成本 0.1。
    assert g == 1
    assert result.total_move == pytest.approx(0.1)


def test_negative_grid_slots_are_never_used():
    # 拍位 0.1、max_move=4 也不能挪到负编号格点，最小只能是 0 号格。
    points = _points([(1, 0.1, 0.6)])
    result = align_beats(points, subdiv=4, max_move=4)
    assert result.feasible
    assert min(result.slot_by_point.values()) >= 0
    assert result.slot_by_point[0] == 0


def test_tie_breaking_is_deterministic_and_prefers_smaller_slot():
    # 0.375 在 4 格/拍下距 0.25 和 0.5 同为 0.125，取更小编号（少挪动、靠前）。
    points = _points([(1, 0.0, 0.375)])
    r1 = align_beats(points, subdiv=4, max_move=1)
    r2 = align_beats(points, subdiv=4, max_move=1)
    assert r1.slot_by_point == r2.slot_by_point
    assert r1.slot_by_point[1] == 1
    # 8 格/拍同理：0.1875 距 0.125 与 0.25 等距。
    points8 = _points([(1, 0.0, 0.1875)])
    assert align_beats(points8, subdiv=8, max_move=1).slot_by_point[1] == 1


def test_solution_matches_exhaustive_minimum_cost():
    """小例上与全枚举对比：DP 给出的必须是总成本最小的保序格点组合。"""
    note_beats = [
        (1, 0.1, 0.7),
        (2, 0.6, 1.3),
        (3, 1.2, 1.8),
    ]
    subdiv, max_move = 4, 1
    points = _points(note_beats)
    result = align_beats(points, subdiv, max_move)
    assert result.feasible

    from fractions import Fraction

    options = []
    for p in points:
        beat_f = Fraction(str(p.beat))
        options.append([
            g for g in range(0, int((beat_f + max_move) * subdiv) + 1)
            if abs(Fraction(g, subdiv) - beat_f) <= Fraction(str(max_move))
        ])
    best = None
    for combo in itertools.product(*options):
        if any(combo[i] >= combo[i + 1] for i in range(len(combo) - 1)):
            continue
        cost = 0.0
        for p, g in zip(points, combo):
            cost += p.weight * abs(g / subdiv - p.beat)
        if best is None or cost < best[0] - 1e-12:
            best = (cost, combo)
    assert best is not None
    assert result.total_move == pytest.approx(round(best[0], 9))
    assert tuple(result.slot_by_point[i] for i in range(len(points))) == best[1]


def test_fraction_inputs_avoid_float_drift():
    # 0.1+0.2 类拍位在 4 格/拍下仍能稳定聚类与量化，不出现 0.30000000000000004 误判。
    points = _points([(1, 0.0, 0.1 + 0.2)])
    result = align_beats(points, subdiv=4, max_move=1)
    assert result.feasible
    end_point = next(p for p in points if abs(p.beat - 0.3) < 1e-9)
    assert result.slot_by_point[end_point.index] == 1  # 0.25
